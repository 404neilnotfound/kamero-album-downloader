"""Command-line interface for downloading full-resolution Kamero albums."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
)

from kamero_core import (
    QUALITY_2K,
    QUALITY_ORIGINAL,
    PhotoItem,
    download_photos_concurrently,
    fetch_album_photos,
    resolve_gallery,
    sanitize_filename,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download full-resolution photos from a public Kamero gallery or album."
    )
    parser.add_argument("url", help="Kamero gallery or album URL (e.g. https://kamero.ai/abc1234?album=<album-uuid>)")
    parser.add_argument(
        "--album",
        default="",
        help="Optional album UUID to download (overrides ?album= in the URL)",
    )
    parser.add_argument(
        "-o",
        "--out",
        default=str(Path(__file__).resolve().parent / "downloads"),
        help="Destination base directory (default: ./downloads)",
    )
    parser.add_argument(
        "--all-albums",
        action="store_true",
        help="Download all albums in the gallery even if the URL points to a single ?album= UUID",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=8,
        help="Number of parallel download threads (default: 8, max: 24)",
    )
    parser.add_argument(
        "--quality",
        choices=[QUALITY_ORIGINAL, QUALITY_2K],
        default=QUALITY_ORIGINAL,
        help="Image quality: 'original' (full camera file) or '2k' (processed WebP). Default: original",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-download files even if they already exist locally",
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="Save all photos directly into --out without Event/Album subfolders",
    )
    args = parser.parse_args(argv)

    console = Console()
    console.print(f"[bold cyan]Resolving gallery:[/] {args.url}")
    gallery = resolve_gallery(args.url)

    console.print(
        f"[bold green]{gallery.event_title}[/] "
        f"({gallery.event_date or 'no date'}) — {gallery.total_photo_count} total photos"
    )

    target_album_id = args.album.strip() or gallery.selected_album_id
    if target_album_id and not args.all_albums:
        target_albums = [a for a in gallery.albums if a.id == target_album_id]
        if not target_albums:
            target_albums = [a for a in gallery.albums if a.photo_count > 0]
    else:
        target_albums = [a for a in gallery.albums if a.photo_count > 0]

    if not target_albums:
        console.print("[yellow]No downloadable albums found in this gallery.[/]")
        return 1

    base_dir = Path(args.out).expanduser()
    root_dir = base_dir if args.flat else base_dir / sanitize_filename(gallery.event_title, "Kamero Gallery")

    tasks: list[tuple[PhotoItem, Path]] = []
    for album in target_albums:
        console.print(f"Indexing album [bold]{album.name}[/] ({album.photo_count} photos)...")
        resolved_name, _, photos = fetch_album_photos(
            event_doc_id=gallery.event_doc_id,
            album_id=album.id,
            album_name=album.name,
            whitelabel_id=gallery.whitelabel_id,
            quality=args.quality,
        )
        album_dir = root_dir if args.flat else root_dir / sanitize_filename(resolved_name, album.id)
        for photo in photos:
            tasks.append((photo, album_dir))

    console.print(f"Ready to process [bold]{len(tasks)}[/] hi-res photo(s) -> [cyan]{root_dir}[/]")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        DownloadColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task("Downloading", total=len(tasks))

        def on_result(res: dict) -> None:
            progress.advance(task_id, 1)

        summary = download_photos_concurrently(
            tasks=tasks,
            concurrency=args.workers,
            quality=args.quality,
            skip_existing=not args.overwrite,
            preserve_timestamps=True,
            on_result=on_result,
        )

    console.print(
        f"\n[bold green]Finished![/] "
        f"Downloaded: {summary['downloaded']} | "
        f"Skipped: {summary['skipped']} | "
        f"Failed: {summary['failed']} | "
        f"Total data: {summary['bytes'] / (1024 * 1024):.1f} MB"
    )
    return 1 if summary["failed"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
