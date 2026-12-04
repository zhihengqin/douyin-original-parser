"""Link lookup accepts original/source labels, and downloads require a verified file."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from original_parser.client import OriginalParser, ParseError, require_original_link
from tests.test_incomplete_mp4_metadata import respond_with
from tests.test_parser import mp4, verified_result
from tests.test_source_pipeline import CDN, WORK, detail, payload, source_row


class SingleOriginalTests(unittest.TestCase):
    def test_one_complete_original_or_no_result(self):
        for has_audio in (True, False):
            body = mp4(audio=has_audio)
            row = source_row(size=len(body))
            work = detail([row, dict(row, main_url=CDN + "unused.mp4")])
            with self.subTest(has_audio=has_audio), OriginalParser(auto_guest=False) as parser, \
                    patch.object(parser, "detail", return_value=work), \
                    patch.object(parser, "_json", return_value=payload([source_row(quality="normal")])), \
                    patch.object(parser, "_get", side_effect=respond_with(body)):
                if not has_audio:
                    with self.assertRaises(ParseError) as caught:
                        parser.parse(WORK)
                    self.assertEqual(caught.exception.code, "source_unavailable")
                    continue
                result = parser.parse(WORK)
                data = result["data"]
                self.assertEqual(len(data["video_list"]), 1)
                self.assertNotIn("audio_url", data)
                self.assertNotIn("dash_mux_required", data)
                with tempfile.TemporaryDirectory() as folder:
                    dest = Path(folder) / "original.mp4"
                    parser.download(result, dest)
                    self.assertEqual(dest.read_bytes(), body)

    def test_link_only_returns_the_plain_original_address_without_decoding(self):
        work = detail([source_row("playback.mp4", quality="normal", size=2000),
                       source_row("source-label.mp4", quality="source"),
                       source_row("original.mp4")])
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=work), \
                patch("original_parser.client.decode_url", side_effect=AssertionError("unexpected address decoding")), \
                patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
            result = parser.parse(WORK, with_probe=False)
        self.assertEqual(result["data"]["url"], CDN + "original.mp4")
        self.assertIsNone(result["data"]["probe"])

    def test_source_label_is_accepted(self):
        result = verified_result({"urls": [CDN + "source-label.mp4"], "official_quality": "source"})
        self.assertEqual(require_original_link(result)["official_quality"], "source")

    def test_link_only_returns_source_when_original_is_absent(self):
        rows = [source_row("playback.mp4", quality="normal"),
                source_row("source-label.mp4", quality="source")]
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail(rows)), \
                patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
            result = parser.parse(WORK, with_probe=False)
        self.assertEqual(result["data"]["url"], CDN + "source-label.mp4")
        self.assertEqual(result["data"]["official_quality"], "source")

    def test_original_label_is_preferred_over_source(self):
        rows = [source_row("source-label.mp4", quality="source"), source_row("original.mp4")]
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail(rows)), \
                patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
            result = parser.parse(WORK, with_probe=False)
        self.assertEqual(result["data"]["url"], CDN + "original.mp4")
        self.assertEqual(result["data"]["official_quality"], "original")

    def test_link_only_accepts_first_original_address_with_incomplete_metadata(self):
        original = {"quality": "original", "vtype": "mp4", "main_url": "not-a-url",
                    "backup_url_1": CDN + "source.mp4", "vwidth": "unknown",
                    "vheight": "1080", "bitrate": -1}
        rows = [source_row("playback.mp4", quality="normal"),
                {**source_row("split.mp4"), "vtype": "dash"},
                {**source_row("encrypted.mp4"), "encrypt": True},
                {**source_row("conflicting.mp4"), "video_meta": {"quality": "normal"}},
                original]
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail()), \
                patch.object(parser, "_read_catalog", side_effect=[payload(rows)]) as catalog, \
                patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
            data = parser.parse(WORK, with_probe=False)["data"]
        catalog.assert_called_once()
        self.assertEqual(data["url"], CDN + "source.mp4")
        self.assertEqual(data["official_quality"], "original")
        self.assertEqual((data["size_bytes"], data["width"], data["height"]), (0, 0, 1080))
        self.assertIsNone(data["probe"])

    def test_old_or_unverified_result_rejected_before_download_or_refresh(self):
        url = CDN + "video.mp4"
        for where, fields in (("data", {"source_evidence": "official_web_pc_bitrate"}),
                              ("row", {"official_quality": "normal"}),
                              ("data", {"source_selected": False}),
                              ("data", {"probe": None}),
                              ("row", {"audio_urls": [CDN + "audio.mp4"]}),
                              ("data", {"dash_mux_required": True}),
                              ("probe", {"dash": True}),
                              ("probe", {"has_audio": False}),
                              ("data", {"download": {"dash_mux": True}})):
            result = verified_result({"urls": [url]}, expires_at=1)
            data = result["data"]
            targets = {"data": data, "row": data["video_list"][0], "probe": data["probe"]}
            targets[where].update(fields)
            with self.subTest(where=where, fields=fields), tempfile.TemporaryDirectory() as folder, \
                    OriginalParser(auto_guest=False) as parser, patch.object(parser, "parse") as refresh, \
                    patch.object(parser, "_get") as get:
                with self.assertRaises(ParseError) as caught:
                    parser.download(result, Path(folder) / "output" / "original.mp4")
                self.assertEqual(caught.exception.code, "source_unavailable")
                self.assertEqual(list(Path(folder).iterdir()), [])
                refresh.assert_not_called()
                get.assert_not_called()
