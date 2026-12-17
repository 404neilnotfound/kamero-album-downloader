"""Core library for resolving Kamero galleries and downloading full-resolution album photos."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse

import requests

DEFAULT_WHITELABEL_ID = "whitelabel-0"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
APIS_BASE = "https://apis.kamero.ai"
ASSETS_PROCESS_BASE = "https://assets.kamero.ai/process"
CDN_BASE = "https://cdn.kamero.ai"
OGCDN_BASE = "https://ogcdn.kamero.ai"

QUALITY_ORIGINAL = "original"
QUALITY_2K = "2k"

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_WIN_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

CONTENT_TYPE_EXT = {
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/avif": ".avif",
    "image/heic": ".heic",
}

VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".tif", ".tiff"}


@dataclass(slots=True)
class AlbumInfo:
    id: str
    name: str
    photo_count: int
    cover_url: str = ""


@dataclass(slots=True)
class GalleryInfo:
    source_url: str
    short_code: str
    event_doc_id: str
    event_title: str
    event_date: str
    whitelabel_id: str
    photographer: str
    total_photo_count: int
    selected_album_id: str | None
    albums: list[AlbumInfo] = field(default_factory=list)


@dataclass(slots=True)
class PhotoItem:
    id: str
    album_id: str
    album_name: str
    original_name: str
    gcs_key: str
    width: int
    height: int
    clicked_at: str
    full_url: str
    fallback_url: str
    thumb_url: str
    original_key: str = ""
    original_url: str = ""
    target_filename: str = ""


def strip_thumbnail_url(url: str) -> str:
    """Strip resize/transform query params (tr, _p, etc.) from a Kamero asset URL."""
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid URL: {url}")
    qs = parse_qs(parsed.query, keep_blank_values=True)
    if "src" in qs and qs["src"]:
        clean_query = urlencode({"src": qs["src"][0]})
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", clean_query, ""))
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def build_asset_urls(gcs_key: str, original_key: str = "") -> tuple[str, str, str, str]:
    """Return (full_2k_process_url, cdn_2k_url, thumbnail_url, ogcdn_original_url)."""
    clean_key = gcs_key.lstrip("/")
    src_param = f"gcs:kamero-processed-prod/{clean_key}"
    full_url = f"{ASSETS_PROCESS_BASE}?{urlencode({'src': src_param})}"
    fallback_url = f"{CDN_BASE}/{quote(clean_key, safe='/')}"
    thumb_url = f"{ASSETS_PROCESS_BASE}?{urlencode({'src': src_param, 'tr': 'w-400,q-80', '_p': 'kam-ai'})}"
    clean_orig = original_key.lstrip("/")
    original_url = f"{OGCDN_BASE}/{quote(clean_orig, safe='/')}" if clean_orig else ""
    return full_url, fallback_url, thumb_url, original_url


def sanitize_filename(name: str, fallback: str = "unnamed") -> str:
    """Sanitize a filename or folder name for Windows/macOS/Linux filesystems."""
    cleaned = INVALID_WIN_CHARS_RE.sub("_", (name or "").strip())
    cleaned = cleaned.rstrip(" .")
    if not cleaned:
        cleaned = fallback
    stem = Path(cleaned).stem.upper()
    if stem in RESERVED_WIN_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def parse_kamero_url(raw_url: str) -> tuple[str, str, str | None]:
    """Parse a Kamero gallery/album URL into (base_origin, short_code, album_uuid_or_none)."""
    url = raw_url.strip()
    if not url:
        raise ValueError("Please enter a Kamero gallery or album URL.")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"https://{url}"
    parsed = urlparse(url)
    if not parsed.netloc:
        raise ValueError(f"Could not parse host from URL: {raw_url}")

    path_parts = [seg for seg in parsed.path.split("/") if seg]
    if not path_parts:
        raise ValueError("URL must include the gallery code (e.g. https://kamero.ai/abc1234).")
    short_code = path_parts[0]

    qs = parse_qs(parsed.query)
    album_param = qs.get("album", [None])[0]
    selected_album_id = album_param if album_param and UUID_RE.fullmatch(album_param) else None
    base_origin = f"{parsed.scheme}://{parsed.netloc}"
    return base_origin, short_code, selected_album_id


def _extract_rsc_chunks(html: str) -> list[str]:
    """Decode Vinext (.rsc.push) and Next.js App Router (self.__next_f.push) string chunks."""
    chunks: list[str] = []
    patterns = [
        re.compile(r'\.rsc\.push\("((?:[^"\\]|\\.)*)"\)'),
        re.compile(r'self\.__next_f\.push\(\[\s*\d+\s*,\s*"((?:[^"\\]|\\.)*)"\s*\]\)'),
    ]
    for pattern in patterns:
        for match in pattern.finditer(html):
            raw = match.group(1)
            try:
                chunks.append(json.loads(f'"{raw}"'))
            except json.JSONDecodeError:
                continue
    return chunks


def _decode_json_field(text: str, field_name: str) -> Any | None:
    """Decode a JSON array or object value following `"<field_name>":` in text."""
    decoder = json.JSONDecoder()
    marker = f'"{field_name}":'
    start = 0
    while True:
        idx = text.find(marker, start)
        if idx == -1:
            return None
        val_start = idx + len(marker)
        while val_start < len(text) and text[val_start] in " \t\r\n":
            val_start += 1
        if val_start < len(text) and text[val_start] in "{[":
            try:
                obj, _ = decoder.raw_decode(text, val_start)
                return obj
            except json.JSONDecodeError:
                pass
        start = idx + len(marker)


def extract_gallery_metadata_from_html(
    html: str,
    source_url: str,
    short_code: str,
    selected_album_id: str | None,
) -> GalleryInfo:
    """Extract eventDocId, title, date, photographer, and albums from Kamero SSR HTML."""
    chunks = _extract_rsc_chunks(html)
    event_data: dict[str, Any] | None = None
    albums_data: list[dict[str, Any]] | None = None
    profile_data: dict[str, Any] | None = None
    event_photo_count = 0

    for chunk in chunks:
        if '"albums"' in chunk and '"event"' in chunk:
            maybe_albums = _decode_json_field(chunk, "albums")
            maybe_event = _decode_json_field(chunk, "event")
            if isinstance(maybe_albums, list) and isinstance(maybe_event, dict):
                albums_data = maybe_albums
                event_data = maybe_event
                maybe_profile = _decode_json_field(chunk, "profile")
                if isinstance(maybe_profile, dict):
                    profile_data = maybe_profile
                count_match = re.search(r'"eventPhotoCount"\s*:\s*(\d+)', chunk)
                if count_match:
                    event_photo_count = int(count_match.group(1))
                break

    event_doc_id = ""
    event_title = f"Kamero Gallery ({short_code})"
    event_date = ""
    whitelabel_id = DEFAULT_WHITELABEL_ID
    photographer = ""

    if event_data:
        event_doc_id = str(event_data.get("id") or "")
        event_title = str(event_data.get("name") or event_title)
        event_date = str(event_data.get("eventDate") or "")
        if event_data.get("whitelabelId"):
            whitelabel_id = str(event_data["whitelabelId"])

    if profile_data:
        photographer = str(
            profile_data.get("companyName")
            or profile_data.get("name")
            or profile_data.get("businessName")
            or ""
        )

    if not event_doc_id:
        og_match = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            html,
            re.IGNORECASE,
        )
        if og_match:
            uuid_match = UUID_RE.search(og_match.group(1))
            if uuid_match:
                event_doc_id = uuid_match.group(0)

    if not event_doc_id:
        prod_match = re.search(
            r"kamero-processed-prod(?:%2F|/)(" + UUID_RE.pattern + r")",
            html,
            re.IGNORECASE,
        )
        if prod_match:
            event_doc_id = prod_match.group(1)

    if not event_doc_id:
        raise ValueError(
            "Could not locate the event ID in the Kamero page. "
            "Make sure the gallery URL is public and valid."
        )

    if not event_data:
        title_match = re.search(r"<title>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        if title_match:
            raw_title = title_match.group(1).split("|")[0].strip()
            if raw_title:
                event_title = raw_title

    albums: list[AlbumInfo] = []
    if albums_data:
        for item in albums_data:
            aid = str(item.get("id") or "")
            if not aid or aid == "my-photos" or not UUID_RE.fullmatch(aid):
                continue
            count = int(item.get("albumPhotoCount") or 0)
            cover_key = str(
                item.get("coverPhotoGCSProcessedKey")
                or item.get("coverPhotoS3Key")
                or (item.get("firstPhoto") or {}).get("gcsKey")
                or ""
            )
            cover_url = build_asset_urls(cover_key)[2] if cover_key else ""
            albums.append(
                AlbumInfo(
                    id=aid,
                    name=str(item.get("name") or aid),
                    photo_count=count,
                    cover_url=cover_url,
                )
            )
        if not event_photo_count:
            event_photo_count = sum(a.photo_count for a in albums)

    return GalleryInfo(
        source_url=source_url,
        short_code=short_code,
        event_doc_id=event_doc_id,
        event_title=event_title,
        event_date=event_date,
        whitelabel_id=whitelabel_id,
        photographer=photographer,
        total_photo_count=event_photo_count,
        selected_album_id=selected_album_id,
        albums=albums,
    )


def resolve_gallery(raw_url: str, session: requests.Session | None = None) -> GalleryInfo:
    """Fetch a Kamero gallery page and resolve its event and album metadata."""
    base_origin, short_code, selected_album_id = parse_kamero_url(raw_url)
    page_url = f"{base_origin}/{short_code}"
    own_session = session is None
    sess = session or requests.Session()
    try:
        resp = sess.get(
            page_url,
            headers={"User-Agent": DEFAULT_USER_AGENT},
            timeout=25,
        )
        resp.raise_for_status()
        info = extract_gallery_metadata_from_html(
            resp.text,
            source_url=raw_url.strip(),
            short_code=short_code,
            selected_album_id=selected_album_id,
        )

        if not info.albums and selected_album_id:
            home_resp = sess.get(
                f"{APIS_BASE}/v1/album_home",
                params={
                    "eventDocId": info.event_doc_id,
                    "albumDocId": selected_album_id,
                    "whitelabelId": info.whitelabel_id,
                    "skip": 0,
                    "limit": 1,
                    "consistent": "true",
                },
                headers={"User-Agent": DEFAULT_USER_AGENT},
                timeout=20,
            )
            home_resp.raise_for_status()
            payload = home_resp.json()
            count = int(payload.get("albumPhotoCount") or 0)
            info.albums.append(
                AlbumInfo(
                    id=selected_album_id,
                    name=str(payload.get("name") or selected_album_id),
                    photo_count=count,
                )
            )
            info.total_photo_count = count

        return info
    finally:
        if own_session:
            sess.close()


def _photo_from_api_dict(raw: dict[str, Any], album_id: str, album_name: str, event_doc_id: str) -> PhotoItem | None:
    photo_id = str(raw.get("id") or "")
    gcs_key = str(raw.get("gcsKey") or "").strip()
    if not gcs_key:
        s3_name = str(raw.get("s3FileName") or "").strip()
        if s3_name:
            ev = str(raw.get("event") or event_doc_id).strip()
            gcs_key = f"{ev}/{s3_name}" if "/" not in s3_name and ev else s3_name
    original_key = str(raw.get("originalKey") or "").strip()
    if not photo_id or (not gcs_key and not original_key):
        return None

    full_url, fallback_url, thumb_url, original_url = build_asset_urls(gcs_key or original_key, original_key)
    return PhotoItem(
        id=photo_id,
        album_id=album_id,
        album_name=album_name,
        original_name=str(raw.get("name") or f"{photo_id}.jpg"),
        gcs_key=gcs_key,
        width=int(raw.get("width") or 0),
        height=int(raw.get("height") or 0),
        clicked_at=str(raw.get("clickedAt") or ""),
        full_url=full_url,
        fallback_url=fallback_url,
        thumb_url=thumb_url,
        original_key=original_key,
        original_url=original_url,
    )


def assign_target_filenames(photos: list[PhotoItem], quality: str = QUALITY_ORIGINAL) -> None:
    """Deterministically assign collision-free local filenames for an album's photos."""
    used: set[str] = set()
    for photo in photos:
        raw_name = sanitize_filename(photo.original_name, fallback=photo.id)
        stem = Path(raw_name).stem

        if quality == QUALITY_ORIGINAL and photo.original_key:
            source_ext = Path(photo.original_key).suffix.lower() or Path(raw_name).suffix.lower()
            ext = source_ext if source_ext in VALID_IMAGE_EXTS else ".jpg"
        else:
            gcs_ext = Path(photo.gcs_key).suffix.lower()
            ext = gcs_ext if gcs_ext in VALID_IMAGE_EXTS else ".webp"

        candidate = f"{stem}{ext}"
        key = candidate.lower()
        if key in used:
            candidate = f"{stem}_{photo.id[:8]}{ext}"
            key = candidate.lower()
            counter = 2
            while key in used:
                candidate = f"{stem}_{photo.id[:8]}_{counter}{ext}"
                key = candidate.lower()
                counter += 1
        used.add(key)
        photo.target_filename = candidate


def fetch_album_photos(
    event_doc_id: str,
    album_id: str,
    album_name: str = "",
    whitelabel_id: str = DEFAULT_WHITELABEL_ID,
    quality: str = QUALITY_ORIGINAL,
    session: requests.Session | None = None,
    on_page: Callable[[int, int | None], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, int, list[PhotoItem]]:
    """Fetch all photo records for a single Kamero album via paginated API calls."""
    own_session = session is None
    sess = session or requests.Session()
    try:
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        home_resp = sess.get(
            f"{APIS_BASE}/v1/album_home",
            params={
                "eventDocId": event_doc_id,
                "albumDocId": album_id,
                "whitelabelId": whitelabel_id,
                "skip": 0,
                "limit": 48,
                "consistent": "true",
            },
            headers=headers,
            timeout=25,
        )
        home_resp.raise_for_status()
        home_data = home_resp.json()

        resolved_name = str(home_data.get("name") or album_name or album_id)
        expected_count = int(home_data.get("albumPhotoCount") or 0)
        initial_raw = home_data.get("photos") or []

        photos: list[PhotoItem] = []
        seen_ids: set[str] = set()

        for item in initial_raw:
            photo = _photo_from_api_dict(item, album_id, resolved_name, event_doc_id)
            if photo and photo.id not in seen_ids:
                seen_ids.add(photo.id)
                photos.append(photo)

        if on_page:
            on_page(len(photos), expected_count or None)

        skip = len(initial_raw)
        while skip > 0 and (expected_count == 0 or len(photos) < expected_count):
            if cancel_event and cancel_event.is_set():
                break
            page_resp = sess.get(
                f"{APIS_BASE}/v1/photo_list_by_album",
                params={
                    "eventDocId": event_doc_id,
                    "albumDocId": album_id,
                    "whitelabelId": whitelabel_id,
                    "skip": skip,
                    "limit": 100,
                    "consistent": "true",
                },
                headers=headers,
                timeout=25,
            )
            page_resp.raise_for_status()
            batch = page_resp.json()
            if not isinstance(batch, list) or not batch:
                break

            added = 0
            for item in batch:
                photo = _photo_from_api_dict(item, album_id, resolved_name, event_doc_id)
                if photo and photo.id not in seen_ids:
                    seen_ids.add(photo.id)
                    photos.append(photo)
                    added += 1

            skip += len(batch)
            if on_page:
                on_page(len(photos), expected_count or None)
            if added == 0:
                break

        assign_target_filenames(photos, quality=quality)
        return resolved_name, expected_count or len(photos), photos
    finally:
        if own_session:
            sess.close()


def _parse_iso_timestamp(iso_str: str) -> float | None:
    if not iso_str:
        return None
    try:
        cleaned = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _adjust_extension_for_content_type(path: Path, content_type: str) -> Path:
    ct = (content_type or "").split(";")[0].strip().lower()
    ext = CONTENT_TYPE_EXT.get(ct)
    if ext and path.suffix.lower() != ext:
        # Keep .jpeg if target already uses .jpeg and server sends image/jpeg
        if ext == ".jpg" and path.suffix.lower() == ".jpeg":
            return path
        return path.with_suffix(ext)
    return path


def _candidate_urls_for_quality(photo: PhotoItem, quality: str) -> list[tuple[str, str]]:
    """Return ordered list of (url, tier_label) candidates for a photo."""
    candidates: list[tuple[str, str]] = []
    if quality == QUALITY_ORIGINAL and photo.original_url:
        candidates.append((photo.original_url, QUALITY_ORIGINAL))
    if photo.fallback_url:
        candidates.append((photo.fallback_url, QUALITY_2K))
    if photo.full_url:
        candidates.append((photo.full_url, QUALITY_2K))
    return candidates


def download_single_photo(
    photo: PhotoItem,
    album_dir: Path,
    session: requests.Session,
    quality: str = QUALITY_ORIGINAL,
    skip_existing: bool = True,
    preserve_timestamps: bool = True,
    max_retries: int = 3,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Download one full-resolution photo atomically to album_dir."""
    dest_path = album_dir / photo.target_filename
    if skip_existing and dest_path.exists() and dest_path.stat().st_size > 0:
        tier = QUALITY_ORIGINAL if (quality == QUALITY_ORIGINAL and photo.original_url) else QUALITY_2K
        return {
            "status": "skipped",
            "quality": tier,
            "photo": photo,
            "path": str(dest_path),
            "bytes": dest_path.stat().st_size,
        }

    candidates = _candidate_urls_for_quality(photo, quality)
    if not candidates:
        return {"status": "failed", "quality": quality, "photo": photo, "error": "No image URL available"}

    last_error = ""
    # Try primary candidate up to max_retries; if Original returns 404/403, fall back immediately to 2K
    cand_idx = 0
    attempt = 0
    while cand_idx < len(candidates):
        if cancel_event and cancel_event.is_set():
            return {"status": "cancelled", "quality": quality, "photo": photo, "error": "Cancelled"}

        target_url, tier_label = candidates[cand_idx]
        part_path = album_dir / f".{photo.target_filename}.{threading.get_ident()}.part"
        try:
            with session.get(
                target_url,
                headers={"User-Agent": DEFAULT_USER_AGENT},
                stream=True,
                timeout=(15, 60),
            ) as resp:
                if resp.status_code in (403, 404) and cand_idx + 1 < len(candidates):
                    last_error = f"HTTP {resp.status_code} on {target_url}"
                    cand_idx += 1
                    attempt = 0
                    continue

                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "")
                if content_type and not content_type.lower().startswith("image/"):
                    raise ValueError(f"Unexpected Content-Type: {content_type}")

                final_path = _adjust_extension_for_content_type(dest_path, content_type)
                if skip_existing and final_path.exists() and final_path.stat().st_size > 0:
                    return {
                        "status": "skipped",
                        "quality": tier_label,
                        "photo": photo,
                        "path": str(final_path),
                        "bytes": final_path.stat().st_size,
                    }

                total_bytes = 0
                with open(part_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=131072):
                        if cancel_event and cancel_event.is_set():
                            raise InterruptedError("Cancelled")
                        if chunk:
                            fh.write(chunk)
                            total_bytes += len(chunk)

                if total_bytes == 0:
                    raise ValueError("Downloaded 0 bytes")

                os.replace(part_path, final_path)

                if preserve_timestamps:
                    ts = _parse_iso_timestamp(photo.clicked_at)
                    if ts is not None:
                        try:
                            os.utime(final_path, (ts, ts))
                        except OSError:
                            pass

                return {
                    "status": "downloaded",
                    "quality": tier_label,
                    "photo": photo,
                    "path": str(final_path),
                    "bytes": total_bytes,
                }
        except Exception as exc:
            last_error = str(exc)
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass
            if isinstance(exc, InterruptedError):
                return {"status": "cancelled", "quality": quality, "photo": photo, "error": "Cancelled"}

            attempt += 1
            if attempt < max_retries:
                time.sleep(0.8 * (2 ** (attempt - 1)))
            else:
                cand_idx += 1
                attempt = 0

    return {
        "status": "failed",
        "quality": quality,
        "photo": photo,
        "error": last_error or "Download failed",
    }


def download_photos_concurrently(
    tasks: list[tuple[PhotoItem, Path]],
    concurrency: int = 8,
    quality: str = QUALITY_ORIGINAL,
    skip_existing: bool = True,
    preserve_timestamps: bool = True,
    cancel_event: threading.Event | None = None,
    on_result: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    """Download (PhotoItem, album_dir) pairs with a thread pool and pooled HTTP sessions."""
    summary = {"downloaded": 0, "skipped": 0, "failed": 0, "cancelled": 0, "bytes": 0}
    if not tasks:
        return summary

    for _, album_dir in tasks:
        album_dir.mkdir(parents=True, exist_ok=True)

    thread_local = threading.local()

    def get_session() -> requests.Session:
        sess = getattr(thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            thread_local.session = sess
        return sess

    def worker(photo: PhotoItem, album_dir: Path) -> dict[str, Any]:
        return download_single_photo(
            photo=photo,
            album_dir=album_dir,
            session=get_session(),
            quality=quality,
            skip_existing=skip_existing,
            preserve_timestamps=preserve_timestamps,
            cancel_event=cancel_event,
        )

    workers = max(1, min(int(concurrency), 24))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        task_iter = iter(tasks)

        for _ in range(workers * 2):
            try:
                p, d = next(task_iter)
            except StopIteration:
                break
            pending.add(pool.submit(worker, p, d))

        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                res = fut.result()
                status = res["status"]
                summary[status] = summary.get(status, 0) + 1
                if status in ("downloaded", "skipped"):
                    summary["bytes"] += int(res.get("bytes", 0))
                if on_result:
                    on_result(res)

            if not (cancel_event and cancel_event.is_set()):
                while len(pending) < workers * 2:
                    try:
                        p, d = next(task_iter)
                    except StopIteration:
                        break
                    pending.add(pool.submit(worker, p, d))

    return summary
