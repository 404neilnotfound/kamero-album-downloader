"""Native Windows desktop GUI for the Kamero Hi-Res Album Downloader."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from kamero_core import (
    QUALITY_2K,
    QUALITY_ORIGINAL,
    GalleryInfo,
    PhotoItem,
    download_photos_concurrently,
    fetch_album_photos,
    resolve_gallery,
    sanitize_filename,
)

# Graphite + Deep Teal palette
BG_ROOT = "#0b1112"
BG_HEADER = "#002526"
BG_SURFACE = "#14181b"
BG_INPUT = "#0f1316"
BG_BORDER = "#00555A"
TEAL_BTN = "#006D73"
TEAL_BTN_ACTIVE = "#00858C"
TEXT_PRIMARY = "#eef2f6"
TEXT_MUTED = "#aeb8c4"
ACCENT = "#5eead4"
MINT = "#34d399"
AMBER = "#fbbf24"
CORAL = "#fb7185"


def get_app_base_dir() -> Path:
    """Return the folder containing the .exe (when frozen) or script."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 MB"
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.1f} MB"


def format_eta(seconds: float) -> str:
    if seconds < 0 or seconds > 86400:
        return "--"
    sec = int(round(seconds))
    mins, rem = divmod(sec, 60)
    return f"{mins}m {rem}s" if mins else f"{rem}s"


class KameroDesktopApp:
    """Tkinter desktop application for downloading full-resolution Kamero albums."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Kamero Hi-Res Album Downloader")
        self.root.geometry("880x700")
        self.root.minsize(760, 600)
        self.root.configure(bg=BG_ROOT)

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.gallery: GalleryInfo | None = None
        self.album_vars: dict[str, tk.BooleanVar] = {}
        self.cancel_event = threading.Event()
        self.is_running = False
        self.failed_tasks: list[tuple[PhotoItem, Path]] = []
        self.last_output_root = get_app_base_dir() / "downloads"

        # Job metrics
        self.job_total = 0
        self.job_completed = 0
        self.job_downloaded = 0
        self.job_skipped = 0
        self.job_failed = 0
        self.job_bytes = 0
        self.job_started_at = 0.0

        self._configure_styles()
        self._build_ui()
        self.root.after(100, self._drain_queue)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(
            "Teal.Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=TEAL_BTN_ACTIVE,
            bordercolor=BG_BORDER,
            lightcolor=ACCENT,
            darkcolor=TEAL_BTN,
            thickness=18,
        )
        style.configure(
            "Dark.TCombobox",
            fieldbackground=BG_INPUT,
            background=BG_SURFACE,
            foreground=TEXT_PRIMARY,
            bordercolor=BG_BORDER,
            arrowcolor=ACCENT,
        )

    def _make_button(
        self,
        parent: tk.Widget,
        text: str,
        command: Any,
        primary: bool = False,
        danger: bool = False,
    ) -> tk.Button:
        if primary:
            bg, active_bg, fg = TEAL_BTN, TEAL_BTN_ACTIVE, TEXT_PRIMARY
        elif danger:
            bg, active_bg, fg = "#4c1420", "#6e1d2f", "#fecdd3"
        else:
            bg, active_bg, fg = "#1b2328", "#243038", TEXT_PRIMARY

        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=active_bg,
            activeforeground=TEXT_PRIMARY,
            disabledforeground="#64748b",
            relief="flat",
            bd=0,
            padx=14,
            pady=7,
            font=("Segoe UI", 10, "bold" if primary else "normal"),
            cursor="hand2",
        )

    def _build_ui(self) -> None:
        # Header banner
        header = tk.Frame(self.root, bg=BG_HEADER, padx=18, pady=12, highlightbackground=BG_BORDER, highlightthickness=1)
        header.pack(fill="x")

        tk.Label(
            header,
            text="KAMERO HI-RES",
            bg=TEAL_BTN,
            fg=TEXT_PRIMARY,
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=3,
        ).pack(side="left", padx=(0, 10))

        tk.Label(
            header,
            text="Wedding & Event Album Downloader",
            bg=BG_HEADER,
            fg=TEXT_PRIMARY,
            font=("Segoe UI", 13, "bold"),
        ).pack(side="left")

        self.status_badge = tk.Label(
            header,
            text="Ready",
            bg=BG_INPUT,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=3,
        )
        self.status_badge.pack(side="right")

        main = tk.Frame(self.root, bg=BG_ROOT, padx=16, pady=14)
        main.pack(fill="both", expand=True)

        # 1. URL input section
        url_frame = tk.Frame(main, bg=BG_SURFACE, padx=14, pady=12, highlightbackground=BG_BORDER, highlightthickness=1)
        url_frame.pack(fill="x", pady=(0, 10))

        tk.Label(
            url_frame,
            text="1. KAMERO GALLERY URL & OPTIONAL ALBUM ID",
            bg=BG_SURFACE,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        url_row = tk.Frame(url_frame, bg=BG_SURFACE)
        url_row.pack(fill="x")

        self.url_var = tk.StringVar(value="")
        self.url_entry = tk.Entry(
            url_row,
            textvariable=self.url_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=ACCENT,
            relief="flat",
            highlightbackground=BG_BORDER,
            highlightthickness=1,
            font=("Segoe UI", 10),
        )
        self.url_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        self.url_entry.bind("<Return>", lambda _e: self.on_load_gallery())

        self.load_btn = self._make_button(url_row, "Load Gallery", self.on_load_gallery, primary=True)
        self.load_btn.pack(side="left")

        album_id_row = tk.Frame(url_frame, bg=BG_SURFACE)
        album_id_row.pack(fill="x", pady=(8, 0))

        tk.Label(
            album_id_row,
            text="Optional Album ID (UUID):",
            bg=BG_SURFACE,
            fg=TEXT_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 8))

        self.album_id_var = tk.StringVar(value="")
        self.album_id_entry = tk.Entry(
            album_id_row,
            textvariable=self.album_id_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=ACCENT,
            relief="flat",
            highlightbackground=BG_BORDER,
            highlightthickness=1,
            font=("Segoe UI", 9),
            width=40,
        )
        self.album_id_entry.pack(side="left", ipady=4, padx=(0, 10))
        self.album_id_entry.bind("<Return>", lambda _e: self.on_load_gallery())

        tk.Label(
            album_id_row,
            text="Example: https://kamero.ai/abc1234  or  https://kamero.ai/abc1234?album=<uuid>",
            bg=BG_SURFACE,
            fg="#7c8b99",
            font=("Segoe UI", 8),
        ).pack(side="left")

        # Gallery metadata + albums
        self.gallery_meta_label = tk.Label(
            url_frame,
            text="Paste a Kamero URL above and click Load Gallery to list albums.",
            bg=BG_SURFACE,
            fg=TEXT_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.gallery_meta_label.pack(fill="x", pady=(8, 4))

        albums_header = tk.Frame(url_frame, bg=BG_SURFACE)
        albums_header.pack(fill="x")
        self.albums_container = tk.Frame(url_frame, bg=BG_SURFACE)
        self.albums_container.pack(fill="x", pady=(4, 0))

        self.select_all_btn = self._make_button(albums_header, "Select All", self.on_select_all)
        self.select_none_btn = self._make_button(albums_header, "Select None", self.on_select_none)

        # 2. Destination & options
        dest_frame = tk.Frame(main, bg=BG_SURFACE, padx=14, pady=12, highlightbackground="#252d33", highlightthickness=1)
        dest_frame.pack(fill="x", pady=(0, 10))

        tk.Label(
            dest_frame,
            text="2. DESTINATION FOLDER & OPTIONS",
            bg=BG_SURFACE,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        dir_row = tk.Frame(dest_frame, bg=BG_SURFACE)
        dir_row.pack(fill="x")

        self.dir_var = tk.StringVar(value=str(self.last_output_root))
        self.dir_entry = tk.Entry(
            dir_row,
            textvariable=self.dir_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=ACCENT,
            relief="flat",
            highlightbackground=BG_BORDER,
            highlightthickness=1,
            font=("Segoe UI", 10),
        )
        self.dir_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))

        self._make_button(dir_row, "Browse...", self.on_browse_folder).pack(side="left", padx=(0, 6))
        self._make_button(dir_row, "Open Folder", self.on_open_folder).pack(side="left")

        opts_row = tk.Frame(dest_frame, bg=BG_SURFACE)
        opts_row.pack(fill="x", pady=(10, 0))

        self.opt_subfolders = tk.BooleanVar(value=True)
        self.opt_skip_existing = tk.BooleanVar(value=True)
        self.opt_timestamps = tk.BooleanVar(value=True)
        self.quality_var = tk.StringVar(value=QUALITY_ORIGINAL)
        self.concurrency_var = tk.StringVar(value="8")

        quality_row = tk.Frame(dest_frame, bg=BG_SURFACE)
        quality_row.pack(fill="x", pady=(10, 0))

        tk.Label(
            quality_row,
            text="Quality:",
            bg=BG_SURFACE,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", padx=(0, 8))

        for label, val in [
            ("Original (Full Camera Res)", QUALITY_ORIGINAL),
            ("2K Processed (Smaller WebP)", QUALITY_2K),
        ]:
            tk.Radiobutton(
                quality_row,
                text=label,
                value=val,
                variable=self.quality_var,
                bg=BG_SURFACE,
                fg=TEXT_PRIMARY,
                selectcolor=BG_INPUT,
                activebackground=BG_SURFACE,
                activeforeground=ACCENT,
                font=("Segoe UI", 9, "bold"),
            ).pack(side="left", padx=(0, 14))

        for text, var in [
            ("Organize Event/Album folders", self.opt_subfolders),
            ("Skip existing (Resume)", self.opt_skip_existing),
            ("Preserve capture dates", self.opt_timestamps),
        ]:
            tk.Checkbutton(
                opts_row,
                text=text,
                variable=var,
                bg=BG_SURFACE,
                fg=TEXT_PRIMARY,
                selectcolor=BG_INPUT,
                activebackground=BG_SURFACE,
                activeforeground=ACCENT,
                font=("Segoe UI", 9),
            ).pack(side="left", padx=(0, 14))

        tk.Label(
            opts_row,
            text="Parallel:",
            bg=BG_SURFACE,
            fg=TEXT_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(4, 4))

        conc_box = ttk.Combobox(
            opts_row,
            textvariable=self.concurrency_var,
            values=("4", "8", "12", "16"),
            width=4,
            state="readonly",
            style="Dark.TCombobox",
        )
        conc_box.pack(side="left")

        actions_row = tk.Frame(dest_frame, bg=BG_SURFACE)
        actions_row.pack(fill="x", pady=(12, 0))

        self.download_btn = self._make_button(
            actions_row, "Download Hi-Res Photos", self.on_start_download, primary=True
        )
        self.download_btn.configure(state="disabled")
        self.download_btn.pack(side="left", padx=(0, 8))

        self.cancel_btn = self._make_button(actions_row, "Cancel", self.on_cancel, danger=True)
        self.cancel_btn.configure(state="disabled")
        self.cancel_btn.pack(side="left", padx=(0, 8))

        self.retry_btn = self._make_button(actions_row, "Retry Failed", self.on_retry_failed)
        self.retry_btn.configure(state="disabled")
        self.retry_btn.pack(side="left")

        # 3. Progress & Log
        prog_frame = tk.Frame(main, bg=BG_SURFACE, padx=14, pady=12, highlightbackground="#252d33", highlightthickness=1)
        prog_frame.pack(fill="both", expand=True)

        tk.Label(
            prog_frame,
            text="3. PROGRESS & ACTIVITY LOG",
            bg=BG_SURFACE,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        self.progress_bar = ttk.Progressbar(
            prog_frame,
            style="Teal.Horizontal.TProgressbar",
            mode="determinate",
            maximum=100,
            value=0,
        )
        self.progress_bar.pack(fill="x", pady=(0, 6))

        self.stats_label = tk.Label(
            prog_frame,
            text="0 / 0 photos (0%)  |  Downloaded: 0  |  Skipped: 0  |  Failed: 0  |  Saved: 0 MB",
            bg=BG_SURFACE,
            fg=TEXT_PRIMARY,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.stats_label.pack(fill="x", pady=(0, 6))

        log_wrap = tk.Frame(prog_frame, bg=BG_INPUT)
        log_wrap.pack(fill="both", expand=True)

        self.log_text = tk.Text(
            log_wrap,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=ACCENT,
            relief="flat",
            font=("Consolas", 9),
            wrap="word",
            state="disabled",
            height=10,
        )
        scrollbar = tk.Scrollbar(log_wrap, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True, padx=6, pady=6)

        self.log_text.tag_configure("info", foreground=TEXT_MUTED)
        self.log_text.tag_configure("ok", foreground=MINT)
        self.log_text.tag_configure("skip", foreground=AMBER)
        self.log_text.tag_configure("err", foreground=CORAL)

    def _append_log(self, message: str, tag: str = "info") -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n", tag)
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 600:
            self.log_text.delete("1.0", f"{line_count - 500}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_status(self, text: str, fg: str = ACCENT) -> None:
        self.status_badge.configure(text=text, fg=fg)

    def _update_selected_button_text(self) -> None:
        if not self.gallery or self.is_running:
            return
        selected_count = sum(
            a.photo_count for a in self.gallery.albums if self.album_vars.get(a.id) and self.album_vars[a.id].get()
        )
        if selected_count > 0:
            self.download_btn.configure(text=f"Download Hi-Res Photos ({selected_count})", state="normal")
        else:
            self.download_btn.configure(text="Download Hi-Res Photos", state="disabled")

    def _render_albums(self, gallery: GalleryInfo) -> None:
        for w in self.albums_container.winfo_children():
            w.destroy()
        self.album_vars.clear()

        if not self.select_all_btn.winfo_ismapped():
            self.select_all_btn.pack(side="left", padx=(0, 6), pady=(2, 4))
            self.select_none_btn.pack(side="left", pady=(2, 4))

        for album in gallery.albums:
            default_checked = (
                album.id == gallery.selected_album_id
                if gallery.selected_album_id
                else album.photo_count > 0
            )
            var = tk.BooleanVar(value=default_checked)
            self.album_vars[album.id] = var
            cb = tk.Checkbutton(
                self.albums_container,
                text=f"{album.name}  ({album.photo_count} photos)",
                variable=var,
                command=self._update_selected_button_text,
                bg=BG_SURFACE,
                fg=TEXT_PRIMARY,
                selectcolor=BG_INPUT,
                activebackground=BG_SURFACE,
                activeforeground=ACCENT,
                font=("Segoe UI", 10, "bold"),
            )
            cb.pack(side="left", padx=(0, 18), pady=2)

        self._update_selected_button_text()

    def on_select_all(self) -> None:
        for var in self.album_vars.values():
            var.set(True)
        self._update_selected_button_text()

    def on_select_none(self) -> None:
        for var in self.album_vars.values():
            var.set(False)
        self._update_selected_button_text()

    def on_browse_folder(self) -> None:
        current = Path(self.dir_var.get().strip() or self.last_output_root)
        initial = str(current) if current.exists() else str(get_app_base_dir())
        chosen = filedialog.askdirectory(title="Select Destination Folder", initialdir=initial)
        if chosen:
            self.dir_var.set(chosen)

    def on_open_folder(self) -> None:
        target = Path(self.last_output_root if self.last_output_root.exists() else self.dir_var.get().strip()).expanduser()
        target.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])

    def on_load_gallery(self) -> None:
        url = self.url_var.get().strip()
        if not url or self.is_running:
            return
        manual_album_id = self.album_id_var.get().strip()
        if manual_album_id and "album=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}album={manual_album_id}"
        self.load_btn.configure(state="disabled", text="Loading...")
        self._set_status("Resolving...", AMBER)
        self._append_log(f"Resolving gallery: {url}", "info")

        def worker() -> None:
            try:
                info = resolve_gallery(url)
                if manual_album_id:
                    info.selected_album_id = manual_album_id
                self.ui_queue.put(("resolved", info))
            except Exception as exc:
                self.ui_queue.put(("resolve_error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def on_start_download(self) -> None:
        if not self.gallery or self.is_running:
            return
        selected_albums = [
            a for a in self.gallery.albums if self.album_vars.get(a.id) and self.album_vars[a.id].get()
        ]
        if not selected_albums:
            messagebox.showinfo("No Album Selected", "Please select at least one album to download.")
            return

        base_dir = Path(self.dir_var.get().strip() or (get_app_base_dir() / "downloads")).expanduser()
        organize = self.opt_subfolders.get()
        skip_existing = self.opt_skip_existing.get()
        preserve_ts = self.opt_timestamps.get()
        quality = self.quality_var.get() or QUALITY_ORIGINAL
        concurrency = int(self.concurrency_var.get() or "8")
        self.active_quality = quality

        root_dir = base_dir / sanitize_filename(self.gallery.event_title, "Kamero Gallery") if organize else base_dir
        self.last_output_root = root_dir
        self._begin_run_ui(sum(a.photo_count for a in selected_albums))
        self.failed_tasks = []

        gallery = self.gallery

        def worker() -> None:
            try:
                all_tasks: list[tuple[PhotoItem, Path]] = []
                for album in selected_albums:
                    if self.cancel_event.is_set():
                        break
                    self.ui_queue.put(("log", (f"Indexing album '{album.name}'...", "info")))

                    def on_page(count: int, expected: int | None, alb_name: str = album.name) -> None:
                        self.ui_queue.put(("indexing", (alb_name, count, expected)))

                    resolved_name, _, photos = fetch_album_photos(
                        event_doc_id=gallery.event_doc_id,
                        album_id=album.id,
                        album_name=album.name,
                        whitelabel_id=gallery.whitelabel_id,
                        quality=quality,
                        on_page=on_page,
                        cancel_event=self.cancel_event,
                    )
                    album_dir = root_dir / sanitize_filename(resolved_name, album.id) if organize else root_dir
                    album_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        manifest = {
                            "eventTitle": gallery.event_title,
                            "eventDocId": gallery.event_doc_id,
                            "albumId": album.id,
                            "albumName": resolved_name,
                            "photoCount": len(photos),
                            "photos": [asdict(p) for p in photos],
                        }
                        (album_dir / "_album_metadata.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                    except OSError:
                        pass

                    for p in photos:
                        all_tasks.append((p, album_dir))

                if self.cancel_event.is_set():
                    self.ui_queue.put(("done", {"cancelled": True}))
                    return

                self.ui_queue.put(("start_tasks", len(all_tasks)))
                self._execute_download_tasks(all_tasks, quality, skip_existing, preserve_ts, concurrency)
            except Exception as exc:
                self.ui_queue.put(("job_error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def on_retry_failed(self) -> None:
        if self.is_running or not self.failed_tasks:
            return
        tasks = list(self.failed_tasks)
        self.failed_tasks = []
        self._begin_run_ui(len(tasks))
        preserve_ts = self.opt_timestamps.get()
        quality = getattr(self, "active_quality", self.quality_var.get() or QUALITY_ORIGINAL)
        concurrency = int(self.concurrency_var.get() or "8")

        def worker() -> None:
            try:
                self.ui_queue.put(("start_tasks", len(tasks)))
                self._execute_download_tasks(tasks, quality, False, preserve_ts, concurrency)
            except Exception as exc:
                self.ui_queue.put(("job_error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _execute_download_tasks(
        self,
        tasks: list[tuple[PhotoItem, Path]],
        quality: str,
        skip_existing: bool,
        preserve_ts: bool,
        concurrency: int,
    ) -> None:
        dir_by_id = {p.id: d for p, d in tasks}

        def on_result(res: dict[str, Any]) -> None:
            self.ui_queue.put(("photo_result", (res, dir_by_id.get(res["photo"].id))))

        summary = download_photos_concurrently(
            tasks=tasks,
            concurrency=concurrency,
            quality=quality,
            skip_existing=skip_existing,
            preserve_timestamps=preserve_ts,
            cancel_event=self.cancel_event,
            on_result=on_result,
        )
        self.ui_queue.put(("done", {"cancelled": self.cancel_event.is_set(), "summary": summary}))

    def _begin_run_ui(self, estimated_total: int) -> None:
        self.is_running = True
        self.cancel_event.clear()
        self.job_total = estimated_total
        self.job_completed = 0
        self.job_downloaded = 0
        self.job_skipped = 0
        self.job_failed = 0
        self.job_bytes = 0
        self.job_started_at = time.time()

        self.load_btn.configure(state="disabled")
        self.download_btn.configure(state="disabled")
        self.retry_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress_bar["value"] = 0
        self._set_status("Indexing...", AMBER)
        self._refresh_stats_label()

    def on_cancel(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.cancel_btn.configure(state="disabled")
            self._set_status("Cancelling...", AMBER)
            self._append_log("Cancelling after in-flight downloads finish...", "skip")

    def _refresh_stats_label(self) -> None:
        pct = int((self.job_completed / self.job_total) * 100) if self.job_total > 0 else 0
        pct = min(100, pct)
        self.progress_bar["value"] = pct
        elapsed = max(0.1, time.time() - self.job_started_at) if self.job_started_at else 0.1
        rate = self.job_completed / elapsed
        eta = format_eta((self.job_total - self.job_completed) / rate) if rate > 0 and self.job_total > self.job_completed else "--"
        self.stats_label.configure(
            text=(
                f"{self.job_completed} / {self.job_total} ({pct}%)  |  "
                f"Downloaded: {self.job_downloaded}  |  Skipped: {self.job_skipped}  |  "
                f"Failed: {self.job_failed}  |  Saved: {format_bytes(self.job_bytes)}  |  ETA: {eta}"
            )
        )

    def _drain_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "resolved":
                    info: GalleryInfo = payload
                    self.gallery = info
                    meta = f"{info.event_title}"
                    if info.event_date:
                        meta += f"  ·  {info.event_date}"
                    meta += f"  ·  {info.total_photo_count} total photos"
                    if info.photographer:
                        meta += f"  ·  {info.photographer}"
                    self.gallery_meta_label.configure(text=meta, fg=TEXT_PRIMARY)
                    self._render_albums(info)
                    self.load_btn.configure(state="normal", text="Load Gallery")
                    self._set_status("Gallery Loaded", ACCENT)
                    self._append_log(f"Loaded '{info.event_title}' ({len(info.albums)} albums).", "ok")
                elif kind == "resolve_error":
                    self.load_btn.configure(state="normal", text="Load Gallery")
                    self._set_status("Error", CORAL)
                    self._append_log(f"Failed to load gallery: {payload}", "err")
                    messagebox.showerror("Gallery Error", payload)
                elif kind == "log":
                    msg, tag = payload
                    self._append_log(msg, tag)
                elif kind == "indexing":
                    alb_name, count, expected = payload
                    self._set_status(f"Indexing {alb_name} ({count}/{expected or '?'})", AMBER)
                elif kind == "start_tasks":
                    self.job_total = int(payload)
                    self._set_status("Downloading...", ACCENT)
                    self._append_log(f"Starting hi-res download of {self.job_total} photo(s) -> {self.last_output_root}", "info")
                    self._refresh_stats_label()
                elif kind == "photo_result":
                    res, album_dir = payload
                    photo: PhotoItem = res["photo"]
                    status = res["status"]
                    b = int(res.get("bytes", 0))
                    self.job_completed += 1
                    if status == "downloaded":
                        self.job_downloaded += 1
                        self.job_bytes += b
                        tier = str(res.get("quality") or "").upper()
                        size_str = f"{b / (1024 * 1024):.1f} MB" if b >= 1024 * 1024 else f"{b / 1024:.0f} KB"
                        saved_name = Path(str(res.get("path") or photo.target_filename)).name
                        self._append_log(
                            f"[SAVED · {tier}] {photo.album_name}/{saved_name} ({size_str})",
                            "ok",
                        )
                    elif status == "skipped":
                        self.job_skipped += 1
                        self.job_bytes += b
                    elif status == "failed":
                        self.job_failed += 1
                        if album_dir:
                            self.failed_tasks.append((photo, album_dir))
                        self._append_log(
                            f"[FAILED] {photo.album_name}/{photo.target_filename}: {res.get('error', '')}",
                            "err",
                        )
                    self._refresh_stats_label()
                elif kind == "done":
                    self.is_running = False
                    self.load_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    self._update_selected_button_text()
                    self.retry_btn.configure(state="normal" if self.failed_tasks else "disabled")
                    self._refresh_stats_label()
                    if payload.get("cancelled"):
                        self._set_status("Cancelled", AMBER)
                        self._append_log("Download cancelled.", "skip")
                    else:
                        self._set_status("Completed", MINT)
                        self._append_log(
                            f"Completed! Downloaded {self.job_downloaded}, skipped {self.job_skipped}, failed {self.job_failed}.",
                            "ok",
                        )
                elif kind == "job_error":
                    self.is_running = False
                    self.load_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    self._update_selected_button_text()
                    self._set_status("Error", CORAL)
                    self._append_log(f"Error: {payload}", "err")
                    messagebox.showerror("Download Error", payload)
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self._drain_queue)


def main() -> None:
    root = tk.Tk()
    KameroDesktopApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
