"""Local web server and download job coordinator for the Kamero Hi-Res Album Downloader."""

from __future__ import annotations

from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid
import webbrowser

from kamero_core import (
    DEFAULT_WHITELABEL_ID,
    QUALITY_2K,
    QUALITY_ORIGINAL,
    PhotoItem,
    download_photos_concurrently,
    fetch_album_photos,
    resolve_gallery,
    sanitize_filename,
)

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
DEFAULT_DOWNLOAD_DIR = APP_DIR / "downloads"


class DownloadJobManager:
    """Thread-safe manager for background album download jobs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._failed_tasks: dict[str, list[tuple[PhotoItem, Path]]] = {}
        self._active_job_id: str | None = None

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            snapshot = dict(job)
            snapshot["recentItems"] = list(job["recentItems"])
            snapshot["failedItems"] = list(job["failedItems"])
            snapshot["albumStats"] = [dict(a) for a in job["albumStats"]]
            return snapshot

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            job = self._jobs.get(job_id)
            if not ev or not job:
                return False
            ev.set()
            if job["phase"] in ("indexing", "downloading"):
                job["message"] = "Cancelling after in-flight downloads finish..."
            return True

    def start_job(self, payload: dict[str, Any]) -> str:
        with self._lock:
            if self._active_job_id:
                active = self._jobs.get(self._active_job_id)
                if active and active["phase"] in ("indexing", "downloading"):
                    raise RuntimeError("A download job is already running. Cancel it first.")

            job_id = uuid.uuid4().hex[:12]
            cancel_event = threading.Event()
            self._cancel_events[job_id] = cancel_event
            self._failed_tasks[job_id] = []
            self._active_job_id = job_id

            output_dir = str(Path(payload.get("outputDir") or DEFAULT_DOWNLOAD_DIR).expanduser())
            albums = payload.get("albums") or []
            self._jobs[job_id] = {
                "jobId": job_id,
                "phase": "indexing",
                "message": "Fetching album photo lists from Kamero...",
                "eventTitle": payload.get("eventTitle") or "Kamero Gallery",
                "eventDocId": payload.get("eventDocId") or "",
                "whitelabelId": payload.get("whitelabelId") or DEFAULT_WHITELABEL_ID,
                "outputDir": output_dir,
                "resolvedOutputRoot": output_dir,
                "organizeSubfolders": bool(payload.get("organizeSubfolders", True)),
                "quality": str(payload.get("quality") or QUALITY_ORIGINAL),
                "skipExisting": bool(payload.get("skipExisting", True)),
                "preserveTimestamps": bool(payload.get("preserveTimestamps", True)),
                "concurrency": max(1, min(int(payload.get("concurrency", 8)), 24)),
                "total": sum(int(a.get("photoCount") or 0) for a in albums),
                "indexed": 0,
                "completed": 0,
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
                "cancelled": 0,
                "bytesDownloaded": 0,
                "startedAt": time.time(),
                "finishedAt": None,
                "currentAlbum": "",
                "albumStats": [
                    {
                        "id": a.get("id", ""),
                        "name": a.get("name", ""),
                        "expected": int(a.get("photoCount") or 0),
                        "indexed": 0,
                        "downloaded": 0,
                        "skipped": 0,
                        "failed": 0,
                    }
                    for a in albums
                ],
                "recentItems": [],
                "failedItems": [],
                "error": "",
            }

        thread = threading.Thread(
            target=self._run_job,
            args=(job_id, payload, cancel_event),
            daemon=True,
        )
        thread.start()
        return job_id

    def retry_failed(self, source_job_id: str) -> str:
        with self._lock:
            src_job = self._jobs.get(source_job_id)
            failed_tasks = list(self._failed_tasks.get(source_job_id) or [])
            if not src_job:
                raise ValueError("Source job not found.")
            if not failed_tasks:
                raise ValueError("No failed items to retry.")
            if self._active_job_id:
                active = self._jobs.get(self._active_job_id)
                if active and active["phase"] in ("indexing", "downloading"):
                    raise RuntimeError("Another download job is already running.")

            job_id = uuid.uuid4().hex[:12]
            cancel_event = threading.Event()
            self._cancel_events[job_id] = cancel_event
            self._failed_tasks[job_id] = []
            self._active_job_id = job_id

            self._jobs[job_id] = {
                "jobId": job_id,
                "phase": "downloading",
                "message": f"Retrying {len(failed_tasks)} failed photo(s)...",
                "eventTitle": src_job["eventTitle"],
                "eventDocId": src_job["eventDocId"],
                "whitelabelId": src_job["whitelabelId"],
                "outputDir": src_job["outputDir"],
                "resolvedOutputRoot": src_job["resolvedOutputRoot"],
                "organizeSubfolders": src_job["organizeSubfolders"],
                "skipExisting": False,
                "preserveTimestamps": src_job["preserveTimestamps"],
                "concurrency": src_job["concurrency"],
                "total": len(failed_tasks),
                "indexed": len(failed_tasks),
                "completed": 0,
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
                "cancelled": 0,
                "bytesDownloaded": 0,
                "startedAt": time.time(),
                "finishedAt": None,
                "currentAlbum": "Retry Failed",
                "albumStats": [],
                "recentItems": [],
                "failedItems": [],
                "error": "",
            }

        thread = threading.Thread(
            target=self._run_tasks,
            args=(
                job_id,
                failed_tasks,
                src_job.get("quality", QUALITY_ORIGINAL),
                False,
                src_job["preserveTimestamps"],
                src_job["concurrency"],
                cancel_event,
            ),
            daemon=True,
        )
        thread.start()
        return job_id

    def _run_job(self, job_id: str, payload: dict[str, Any], cancel_event: threading.Event) -> None:
        try:
            event_doc_id = str(payload["eventDocId"])
            whitelabel_id = str(payload.get("whitelabelId") or DEFAULT_WHITELABEL_ID)
            event_title = str(payload.get("eventTitle") or "Kamero Gallery")
            albums = payload.get("albums") or []
            base_dir = Path(payload.get("outputDir") or DEFAULT_DOWNLOAD_DIR).expanduser()
            organize = bool(payload.get("organizeSubfolders", True))
            quality = str(payload.get("quality") or QUALITY_ORIGINAL)
            if quality not in (QUALITY_ORIGINAL, QUALITY_2K):
                quality = QUALITY_ORIGINAL
            skip_existing = bool(payload.get("skipExisting", True))
            preserve_ts = bool(payload.get("preserveTimestamps", True))
            concurrency = max(1, min(int(payload.get("concurrency", 8)), 24))

            if organize:
                root_dir = base_dir / sanitize_filename(event_title, "Kamero Gallery")
            else:
                root_dir = base_dir

            with self._lock:
                self._jobs[job_id]["resolvedOutputRoot"] = str(root_dir)

            all_tasks: list[tuple[PhotoItem, Path]] = []
            indexed_total = 0

            for idx, album in enumerate(albums):
                if cancel_event.is_set():
                    break
                album_id = str(album["id"])
                album_name = str(album.get("name") or album_id)

                with self._lock:
                    self._jobs[job_id]["currentAlbum"] = album_name
                    self._jobs[job_id]["message"] = f"Indexing album '{album_name}'..."

                def on_page(count: int, expected: int | None, album_idx: int = idx, base_count: int = indexed_total) -> None:
                    with self._lock:
                        job = self._jobs[job_id]
                        job["albumStats"][album_idx]["indexed"] = count
                        if expected is not None:
                            job["albumStats"][album_idx]["expected"] = expected
                        job["indexed"] = base_count + count

                resolved_name, _, photos = fetch_album_photos(
                    event_doc_id=event_doc_id,
                    album_id=album_id,
                    album_name=album_name,
                    whitelabel_id=whitelabel_id,
                    quality=quality,
                    on_page=on_page,
                    cancel_event=cancel_event,
                )

                indexed_total += len(photos)
                album_dir = root_dir / sanitize_filename(resolved_name, album_id) if organize else root_dir
                album_dir.mkdir(parents=True, exist_ok=True)

                # Save lightweight manifest so user has original names, timestamps, and full-res links
                manifest_path = album_dir / "_album_metadata.json"
                try:
                    manifest_data = {
                        "eventTitle": event_title,
                        "eventDocId": event_doc_id,
                        "albumId": album_id,
                        "albumName": resolved_name,
                        "photoCount": len(photos),
                        "photos": [asdict(p) for p in photos],
                    }
                    manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
                except OSError:
                    pass

                for p in photos:
                    all_tasks.append((p, album_dir))

                with self._lock:
                    job = self._jobs[job_id]
                    job["albumStats"][idx]["name"] = resolved_name
                    job["albumStats"][idx]["indexed"] = len(photos)
                    job["indexed"] = indexed_total

            if cancel_event.is_set():
                with self._lock:
                    job = self._jobs[job_id]
                    job["phase"] = "cancelled"
                    job["finishedAt"] = time.time()
                    job["message"] = "Cancelled during indexing."
                return

            with self._lock:
                job = self._jobs[job_id]
                job["total"] = len(all_tasks)
                job["phase"] = "downloading"
                job["message"] = f"Downloading {len(all_tasks)} hi-res photo(s)..."

            self._run_tasks(job_id, all_tasks, quality, skip_existing, preserve_ts, concurrency, cancel_event)
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job["phase"] = "error"
                job["error"] = str(exc)
                job["message"] = f"Error: {exc}"
                job["finishedAt"] = time.time()

    def _run_tasks(
        self,
        job_id: str,
        tasks: list[tuple[PhotoItem, Path]],
        quality: str,
        skip_existing: bool,
        preserve_ts: bool,
        concurrency: int,
        cancel_event: threading.Event,
    ) -> None:
        try:
            task_dir_by_photo_id = {p.id: d for p, d in tasks}

            def on_result(res: dict[str, Any]) -> None:
                photo: PhotoItem = res["photo"]
                status = res["status"]
                byte_count = int(res.get("bytes", 0))
                with self._lock:
                    job = self._jobs[job_id]
                    job["completed"] += 1
                    job[status] = job.get(status, 0) + 1
                    job["currentAlbum"] = photo.album_name
                    if status in ("downloaded", "skipped"):
                        job["bytesDownloaded"] += byte_count

                    for stat in job["albumStats"]:
                        if stat["id"] == photo.album_id:
                            if status in ("downloaded", "skipped", "failed"):
                                stat[status] += 1
                            break

                    entry = {
                        "id": photo.id,
                        "filename": photo.target_filename,
                        "originalName": photo.original_name,
                        "albumName": photo.album_name,
                        "width": photo.width,
                        "height": photo.height,
                        "bytes": byte_count,
                        "status": status,
                        "thumbUrl": photo.thumb_url,
                        "fullUrl": photo.full_url,
                        "error": res.get("error", ""),
                    }
                    job["recentItems"].insert(0, entry)
                    if len(job["recentItems"]) > 36:
                        job["recentItems"] = job["recentItems"][:36]

                    if status == "failed":
                        job["failedItems"].append(entry)
                        album_dir = task_dir_by_photo_id.get(photo.id)
                        if album_dir:
                            self._failed_tasks[job_id].append((photo, album_dir))

            download_photos_concurrently(
                tasks=tasks,
                concurrency=concurrency,
                quality=quality,
                skip_existing=skip_existing,
                preserve_timestamps=preserve_ts,
                cancel_event=cancel_event,
                on_result=on_result,
            )

            with self._lock:
                job = self._jobs[job_id]
                job["finishedAt"] = time.time()
                if cancel_event.is_set():
                    job["phase"] = "cancelled"
                    job["message"] = (
                        f"Cancelled. Saved {job['downloaded']} new, "
                        f"skipped {job['skipped']}, failed {job['failed']}."
                    )
                else:
                    job["phase"] = "completed"
                    job["message"] = (
                        f"Done! Downloaded {job['downloaded']} hi-res photo(s), "
                        f"skipped {job['skipped']} existing, {job['failed']} failed."
                    )
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job["phase"] = "error"
                job["error"] = str(exc)
                job["message"] = f"Error: {exc}"
                job["finishedAt"] = time.time()


JOB_MANAGER = DownloadJobManager()


def pick_folder_dialog(initial_dir: str | None = None) -> str | None:
    """Open a native folder picker dialog using Tkinter in a clean STA call."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        start_dir = initial_dir if initial_dir and Path(initial_dir).exists() else str(DEFAULT_DOWNLOAD_DIR)
        selected = filedialog.askdirectory(
            title="Select Destination Folder for Wedding Photos",
            initialdir=start_dir,
        )
        return selected or None
    finally:
        root.destroy()


def open_folder_in_explorer(folder_path: str) -> None:
    """Open a local folder in the OS file manager."""
    target = Path(folder_path).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


class KameroRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the web UI and JSON API endpoints."""

    server_version = "KameroDownloader/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-poll request logging while keeping startup logs clean
        return

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            index_file = STATIC_DIR / "index.html"
            if not index_file.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "UI file not found")
                return
            data = index_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if parsed.path == "/api/health":
            self._send_json({
                "ok": True,
                "defaultOutputDir": str(DEFAULT_DOWNLOAD_DIR),
            })
            return

        if parsed.path == "/api/download/status":
            qs = parse_qs(parsed.query)
            job_id = (qs.get("jobId") or [""])[0]
            snapshot = JOB_MANAGER.get_job(job_id)
            if not snapshot:
                self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json(snapshot)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            payload = self._read_json_body()
        except Exception as exc:
            self._send_json({"error": f"Invalid JSON: {exc}"}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/resolve":
            url = str(payload.get("url") or "").strip()
            try:
                info = resolve_gallery(url)
                self._send_json({
                    "sourceUrl": info.source_url,
                    "shortCode": info.short_code,
                    "eventDocId": info.event_doc_id,
                    "eventTitle": info.event_title,
                    "eventDate": info.event_date,
                    "whitelabelId": info.whitelabel_id,
                    "photographer": info.photographer,
                    "totalPhotoCount": info.total_photo_count,
                    "selectedAlbumId": info.selected_album_id,
                    "albums": [
                        {
                            "id": a.id,
                            "name": a.name,
                            "photoCount": a.photo_count,
                            "coverUrl": a.cover_url,
                        }
                        for a in info.albums
                    ],
                })
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/browse-folder":
            try:
                selected = pick_folder_dialog(payload.get("initialDir"))
                self._send_json({"path": selected})
            except Exception as exc:
                self._send_json({"error": f"Folder picker unavailable: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/open-folder":
            folder = str(payload.get("path") or DEFAULT_DOWNLOAD_DIR)
            try:
                open_folder_in_explorer(folder)
                self._send_json({"ok": True})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/download/start":
            try:
                if not payload.get("albums"):
                    raise ValueError("Please select at least one album to download.")
                job_id = JOB_MANAGER.start_job(payload)
                self._send_json({"jobId": job_id})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/download/cancel":
            job_id = str(payload.get("jobId") or "")
            ok = JOB_MANAGER.cancel_job(job_id)
            self._send_json({"cancelled": ok})
            return

        if parsed.path == "/api/download/retry-failed":
            try:
                new_job_id = JOB_MANAGER.retry_failed(str(payload.get("jobId") or ""))
                self._send_json({"jobId": new_job_id})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def _find_available_port(host: str, preferred_port: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, preferred_port))
            return preferred_port
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def run_server(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Start the local web server and optionally open the UI in the default browser."""
    chosen_port = _find_available_port(host, port)
    server = ThreadingHTTPServer((host, chosen_port), KameroRequestHandler)
    url = f"http://{host}:{chosen_port}"
    print(f"Kamero Hi-Res Downloader running at {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    no_browser = "--no-browser" in sys.argv
    port_arg = 8765
    for idx, arg in enumerate(sys.argv):
        if arg == "--port" and idx + 1 < len(sys.argv):
            port_arg = int(sys.argv[idx + 1])
    run_server(port=port_arg, open_browser=not no_browser)
