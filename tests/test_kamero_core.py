"""Unit tests for kamero_core."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from kamero_core import (
    QUALITY_2K,
    QUALITY_ORIGINAL,
    PhotoItem,
    assign_target_filenames,
    build_asset_urls,
    download_single_photo,
    extract_gallery_metadata_from_html,
    fetch_album_photos,
    parse_kamero_url,
    sanitize_filename,
    strip_thumbnail_url,
)


class KameroCoreTests(unittest.TestCase):
    def test_strip_thumbnail_url(self) -> None:
        thumb = (
            "https://assets.kamero.ai/process?"
            "src=gcs%3Akamero-processed-prod%2F00000000-0000-4000-8000-000000000001%2F"
            "00000000-0000-4000-8000-000000000002.webp&tr=w-400%2Cq-80&_p=kam-ai"
        )
        expected = (
            "https://assets.kamero.ai/process?"
            "src=gcs%3Akamero-processed-prod%2F00000000-0000-4000-8000-000000000001%2F"
            "00000000-0000-4000-8000-000000000002.webp"
        )
        self.assertEqual(strip_thumbnail_url(thumb), expected)

    def test_build_asset_urls(self) -> None:
        gcs_key = "00000000-0000-4000-8000-000000000001/00000000-0000-4000-8000-000000000003.webp"
        orig_key = "00000000-0000-4000-8000-000000000001/00000000-0000-4000-8000-000000000003.jpg"
        full_url, cdn_url, thumb_url, orig_url = build_asset_urls(gcs_key, orig_key)
        self.assertEqual(
            full_url,
            "https://assets.kamero.ai/process?src=gcs%3Akamero-processed-prod%2F"
            "00000000-0000-4000-8000-000000000001%2F00000000-0000-4000-8000-000000000003.webp",
        )
        self.assertEqual(cdn_url, f"https://cdn.kamero.ai/{gcs_key}")
        self.assertEqual(orig_url, f"https://ogcdn.kamero.ai/{orig_key}")
        self.assertIn("tr=w-400", thumb_url)

    def test_parse_kamero_url(self) -> None:
        origin, code, album_id = parse_kamero_url(
            "https://kamero.ai/abc1234?album=00000000-0000-4000-8000-000000000010"
        )
        self.assertEqual(origin, "https://kamero.ai")
        self.assertEqual(code, "abc1234")
        self.assertEqual(album_id, "00000000-0000-4000-8000-000000000010")

        origin2, code2, album2 = parse_kamero_url("kamero.ai/abc1234?album=my-photos")
        self.assertEqual(origin2, "https://kamero.ai")
        self.assertEqual(code2, "abc1234")
        self.assertIsNone(album2)

    def test_extract_metadata_from_vinext_rsc_html(self) -> None:
        payload = json.dumps({
            "albums": [
                {"id": "my-photos", "name": "My Photos", "albumPhotoCount": 0},
                {"id": "00000000-0000-4000-8000-000000000011", "name": "Portraits", "albumPhotoCount": 46},
                {"id": "00000000-0000-4000-8000-000000000010", "name": "Ceremony", "albumPhotoCount": 478},
            ],
            "event": {
                "id": "00000000-0000-4000-8000-000000000001",
                "name": "Sample Event Gallery",
                "eventDate": "2025-01-15",
            },
            "eventPhotoCount": 524,
            "profile": {"companyName": "Example Photography"},
        })
        escaped = json.dumps(f'1a:{payload}')
        html = f'<script>(window.__vinext_ap??={{rsc:[]}}).rsc.push({escaped})</script>'

        info = extract_gallery_metadata_from_html(
            html,
            source_url="https://kamero.ai/abc1234",
            short_code="abc1234",
            selected_album_id="00000000-0000-4000-8000-000000000010",
        )
        self.assertEqual(info.event_doc_id, "00000000-0000-4000-8000-000000000001")
        self.assertEqual(info.event_title, "Sample Event Gallery")
        self.assertEqual(info.event_date, "2025-01-15")
        self.assertEqual(info.photographer, "Example Photography")
        self.assertEqual(info.total_photo_count, 524)
        self.assertEqual([a.name for a in info.albums], ["Portraits", "Ceremony"])

    def test_sanitize_and_assign_filenames_dedup(self) -> None:
        self.assertEqual(sanitize_filename('A:B/C*?"<>| '), "A_B_C______")
        self.assertEqual(sanitize_filename("CON"), "_CON")

        p1 = PhotoItem(
            id="11111111-1111-1111-1111-111111111111",
            album_id="a",
            album_name="Wedding",
            original_name="DSC0001.jpg",
            gcs_key="ev/1111.webp",
            width=2560,
            height=1707,
            clicked_at="",
            full_url="https://x",
            fallback_url="https://y",
            thumb_url="https://z",
        )
        p2 = PhotoItem(
            id="22222222-2222-2222-2222-222222222222",
            album_id="a",
            album_name="Wedding",
            original_name="DSC0001.jpg",
            gcs_key="ev/2222.webp",
            width=2560,
            height=1707,
            clicked_at="",
            full_url="https://x",
            fallback_url="https://y",
            thumb_url="https://z",
        )
        assign_target_filenames([p1, p2], quality=QUALITY_2K)
        self.assertEqual(p1.target_filename, "DSC0001.webp")
        self.assertEqual(p2.target_filename, "DSC0001_22222222.webp")

        p1.original_key = "ev/1111.jpg"
        p2.original_key = "ev/2222.jpg"
        assign_target_filenames([p1, p2], quality=QUALITY_ORIGINAL)
        self.assertEqual(p1.target_filename, "DSC0001.jpg")
        self.assertEqual(p2.target_filename, "DSC0001_22222222.jpg")

    def test_fetch_album_photos_pagination(self) -> None:
        home_resp = MagicMock()
        home_resp.json.return_value = {
            "albumPhotoCount": 3,
            "name": "Wedding",
            "photos": [
                {"id": "p1", "name": "A.jpg", "gcsKey": "ev/p1.webp", "width": 2560, "height": 1707},
                {"id": "p2", "name": "B.jpg", "gcsKey": "ev/p2.webp", "width": 2560, "height": 1707},
            ],
        }
        page_resp = MagicMock()
        page_resp.json.return_value = [
            {"id": "p2", "name": "B.jpg", "gcsKey": "ev/p2.webp", "width": 2560, "height": 1707},
            {"id": "p3", "name": "C.jpg", "gcsKey": "ev/p3.webp", "width": 2560, "height": 1707},
        ]
        sess = MagicMock()
        sess.get.side_effect = [home_resp, page_resp]

        name, total, photos = fetch_album_photos("ev", "alb", session=sess)
        self.assertEqual(name, "Wedding")
        self.assertEqual(total, 3)
        self.assertEqual([p.id for p in photos], ["p1", "p2", "p3"])
        self.assertEqual(sess.get.call_count, 2)

    def test_download_single_photo_and_skip_existing(self) -> None:
        photo = PhotoItem(
            id="p1",
            album_id="alb",
            album_name="Wedding",
            original_name="IMG_0001.jpg",
            gcs_key="ev/p1.webp",
            width=2560,
            height=1707,
            clicked_at="2025-01-15T08:54:25Z",
            full_url="https://assets.kamero.ai/process?src=test",
            fallback_url="https://cdn.kamero.ai/ev/p1.webp",
            thumb_url="https://assets.kamero.ai/process?src=test&tr=w-400",
            original_key="ev/p1.jpg",
            original_url="https://ogcdn.kamero.ai/ev/p1.jpg",
            target_filename="IMG_0001.jpg",
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "image/jpeg"}
        mock_resp.iter_content.return_value = [b"\xff\xd8", b"JPEGBYTES"]
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp
        mock_cm.__exit__.return_value = False

        sess = MagicMock()
        sess.get.return_value = mock_cm

        with tempfile.TemporaryDirectory() as tmp:
            album_dir = Path(tmp)
            res1 = download_single_photo(
                photo, album_dir, sess, quality=QUALITY_ORIGINAL, skip_existing=True, preserve_timestamps=True
            )
            self.assertEqual(res1["status"], "downloaded")
            self.assertEqual(res1["quality"], QUALITY_ORIGINAL)
            self.assertEqual((album_dir / "IMG_0001.jpg").read_bytes(), b"\xff\xd8JPEGBYTES")

            res2 = download_single_photo(
                photo, album_dir, sess, quality=QUALITY_ORIGINAL, skip_existing=True, preserve_timestamps=True
            )
            self.assertEqual(res2["status"], "skipped")
            self.assertEqual(sess.get.call_count, 1)

    def test_download_original_404_falls_back_to_2k(self) -> None:
        photo = PhotoItem(
            id="p2",
            album_id="alb",
            album_name="Wedding",
            original_name="IMG_0002.jpg",
            gcs_key="ev/p2.webp",
            width=2560,
            height=1707,
            clicked_at="",
            full_url="https://assets.kamero.ai/process?src=test",
            fallback_url="https://cdn.kamero.ai/ev/p2.webp",
            thumb_url="https://assets.kamero.ai/process?src=test&tr=w-400",
            original_key="ev/p2.jpg",
            original_url="https://ogcdn.kamero.ai/ev/p2.jpg",
            target_filename="IMG_0002.jpg",
        )

        resp_404 = MagicMock()
        resp_404.status_code = 404
        cm_404 = MagicMock()
        cm_404.__enter__.return_value = resp_404
        cm_404.__exit__.return_value = False

        resp_2k = MagicMock()
        resp_2k.status_code = 200
        resp_2k.headers = {"Content-Type": "image/webp"}
        resp_2k.iter_content.return_value = [b"RIFF", b"WEBP"]
        cm_2k = MagicMock()
        cm_2k.__enter__.return_value = resp_2k
        cm_2k.__exit__.return_value = False

        sess = MagicMock()
        sess.get.side_effect = [cm_404, cm_2k]

        with tempfile.TemporaryDirectory() as tmp:
            album_dir = Path(tmp)
            res = download_single_photo(photo, album_dir, sess, quality=QUALITY_ORIGINAL)
            self.assertEqual(res["status"], "downloaded")
            self.assertEqual(res["quality"], QUALITY_2K)
            self.assertEqual(Path(res["path"]).name, "IMG_0002.webp")
            self.assertEqual((album_dir / "IMG_0002.webp").read_bytes(), b"RIFFWEBP")


if __name__ == "__main__":
    unittest.main()
