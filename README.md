# Kamero Album Downloader

Download full-resolution original photos from public Kamero (`kamero.ai`) event and wedding albums directly to your local drive—without manual clicking.

## Features
- **True Original Resolution:** Downloads full camera-resolution files from `https://ogcdn.kamero.ai/<originalKey>` (with automatic fallback to 2K `https://cdn.kamero.ai/<gcsKey>` if an original key is unavailable), or optionally **2K Processed** `.webp` copies.
- **Full Album Pagination:** Resolves gallery metadata and fetches all pages via Kamero's album APIs (`/v1/album_home` + `/v1/photo_list_by_album`), bypassing DOM scroll virtualization.
- **Desktop GUI, CLI, & Web UI:** Includes a standalone Windows desktop app (`kamero_gui.py` / `KameroDownloader.exe`), a terminal runner (`kamero_cli.py`), and an optional browser UI (`server.py`).
- **Safe & Resumable:** Preserves original camera filenames (e.g. `IMG_0001.jpg`), avoids filename collisions, sets file modified timestamps to photo capture times (`clickedAt`), writes atomically via `.part` temp files, and skips already-downloaded files on resume.

## Quick Start (Desktop App)
Double-click **`KameroDownloader.exe`** (from GitHub Releases or built locally) or run:

```powershell
python kamero_gui.py
```

1. Paste any public Kamero gallery URL (e.g. `https://kamero.ai/<gallery-code>`) or album URL (`https://kamero.ai/<gallery-code>?album=<album-uuid>`), or supply an optional Album ID separately.
2. Click **Load Gallery** and select the albums you want to download.
3. Choose your destination folder with **Browse...**, pick **Original** or **2K**, and click **Download Hi-Res Photos**.

## Command-Line Usage
Install dependencies first:

```powershell
python -m pip install -r requirements.txt
```

Download a specific album:

```powershell
python kamero_cli.py "https://kamero.ai/<gallery-code>?album=<album-uuid>" --out "D:\Photos"
```

Or pass the Album ID with `--album`, or download every album in a gallery with `--all-albums`:

```powershell
python kamero_cli.py "https://kamero.ai/<gallery-code>" --album "<album-uuid>" --out "D:\Photos"
python kamero_cli.py "https://kamero.ai/<gallery-code>" --all-albums --workers 12
```

Choose `2k` instead of `original` if you want smaller processed WebP files:

```powershell
python kamero_cli.py "https://kamero.ai/<gallery-code>" --all-albums --quality 2k
```

## Optional Web UI
If you prefer a browser dashboard instead of the desktop window:

```powershell
python server.py
```

## Building a Standalone Windows `.exe`

```powershell
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name KameroDownloader --distpath . kamero_gui.py
```

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
