# Changelog

All notable changes to this project will be documented in this file.

## [1.1.0] - 2026-12-17
### Added
- **Original Camera Resolution Support:** Downloads full-resolution original images from `ogcdn.kamero.ai/<originalKey>` by default, with automatic fallback to 2K `cdn.kamero.ai/<gcsKey>` when an item omits `originalKey`.
- **Quality Selector:** Added `Original (Full Camera Res)` vs `2K Processed (Smaller WebP)` choice across the Desktop GUI, CLI (`--quality`), and Web UI.
- **Standalone Windows Desktop App & `.exe`:** Added `kamero_gui.py` (dark Graphite + Deep Teal `tkinter` GUI) and PyInstaller build support for `KameroDownloader.exe` with no web server or browser required.
- **Optional Album ID Input:** Added a dedicated optional Album ID (UUID) input in the Desktop GUI, Web UI, and CLI (`--album`) so users can enter any gallery URL and/or album ID directly.
- **Repository Hygiene:** Removed all personal/sample gallery URLs and added `.gitignore`, `requirements.txt`, and `CHANGELOG.md`.

## [1.0.0] - 2026-12-17
### Added
- **Kamero Gallery Resolver & Paginator (`kamero_core.py`):** Parses Vinext/Next.js RSC gallery metadata and paginates `/v1/album_home` + `/v1/photo_list_by_album` to retrieve full album photo lists.
- **Concurrent Downloader:** Multi-threaded atomic downloads (`.part` staging), collision-free original camera filenames, `clickedAt` capture timestamp preservation, retries, and resume/skip-existing support.
- **CLI & Web UI:** Added `kamero_cli.py` with `rich` progress bars, `server.py` + `static/index.html` dark-teal local dashboard, `start_app.bat`, and offline unit tests (`tests/test_kamero_core.py`).
