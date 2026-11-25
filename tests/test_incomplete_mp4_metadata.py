import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from original_parser.client import OriginalParser, ParseError
from tests.test_parser import Response, mp4, verified_result
from tests.test_source_pipeline import WORK, detail as source_detail, payload, source_row


MEDIA_URL = "https://v11.douyinvod.com/fixture.mp4"


def incomplete_media():
    # Keep the original box sizes, file length and audio/video handlers intact.
    return ((name, mp4().replace(kind, b"free")) for name, kind in
            (("missing duration", b"mvhd"), ("missing dimensions", b"tkhd")))


def respond_with(content):
    def get(url, *, headers=None):
        if not headers or "Range" not in headers:
            return Response(content, url=url)
        lo, hi = map(int, headers["Range"][6:].split("-"))
        return Response(content[lo:hi + 1], status=206, url=url,
                        headers={"Content-Range": f"bytes {lo}-{hi}/{len(content)}"})

    return get


def candidate(content):
    return {"urls": [MEDIA_URL], "size": len(content),
            "file_hash": hashlib.md5(content).hexdigest()}


class IncompleteMediaTests(unittest.TestCase):
    def test_parse_measures_dimensions_omitted_from_official_source(self):
        content = mp4()
        for declared in ({}, {"vwidth": "1920"}, {"vheight": 1080}, {"vwidth": None, "vheight": None}):
            row = source_row(size=len(content))
            del row["vwidth"], row["vheight"]
            row.update(declared)
            with self.subTest(declared=declared), OriginalParser(auto_guest=False) as parser, \
                    patch.object(parser, "detail", return_value=source_detail([row])), \
                    patch.object(parser, "_json", side_effect=AssertionError("unexpected catalog request")), \
                    patch.object(parser, "_get", side_effect=respond_with(content)):
                data = parser.parse(WORK)["data"]
            self.assertEqual((data["width"], data["height"]), (1920, 1080))
            self.assertEqual(data["source_evidence"], "official_quality")

    def test_single_declared_dimension_must_match_at_probe_and_download(self):
        content = mp4()
        for axis, wrong in (("width", 1280), ("height", 720)):
            with self.subTest(axis=axis), tempfile.TemporaryDirectory() as folder, \
                    OriginalParser(auto_guest=False) as parser, \
                    patch.object(parser, "_get", side_effect=respond_with(content)):
                row = {**candidate(content), axis: wrong}
                with self.assertRaisesRegex(ParseError, "分辨率") as caught:
                    parser.probe(row)
                self.assertEqual(caught.exception.code, "probe_failed")
                with self.assertRaisesRegex(ParseError, "分辨率"):
                    parser._download_once(verified_result(row), Path(folder) / "out.mp4")
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_invalid_declared_dimensions_are_not_treated_as_missing(self):
        with OriginalParser(auto_guest=False) as parser:
            for value in (0, -1, "", "1080p", True, 1920.5):
                with self.subTest(value=value), self.assertRaisesRegex(ParseError, "视频元数据异常"):
                    response = payload([{**source_row(), "vwidth": value}])
                    parser._source_candidates(response, response["video_info"]["data"]["video_id"])

    def test_probe_rejects_unverifiable_container(self):
        for name, content in incomplete_media():
            with self.subTest(case=name), OriginalParser(auto_guest=False) as parser, \
                    patch.object(parser, "_get", side_effect=respond_with(content)):
                row = candidate(content)
                with self.assertRaises(ParseError) as caught:
                    parser.probe(row)
                self.assertEqual(caught.exception.code, "incomplete_media")
                self.assertNotIn("url", row)

    def test_download_does_not_publish_when_hash_matches_but_metadata_is_missing(self):
        for name, content in incomplete_media():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as folder, \
                    OriginalParser(auto_guest=False) as parser, \
                    patch.object(parser, "_get", side_effect=respond_with(content)):
                result = verified_result(candidate(content))
                with self.assertRaises(ParseError) as caught:
                    parser._download_once(result, Path(folder) / "out.mp4")
                self.assertEqual(caught.exception.code, "download_failed")
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_complete_media_supplies_missing_candidate_metadata(self):
        content = mp4()
        row = candidate(content)
        with tempfile.TemporaryDirectory() as folder, OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_get", side_effect=respond_with(content)):
            probe = parser.probe(row)
            self.assertEqual((row["width"], row["height"], probe["duration_seconds"]), (1920, 1080, 2))
            result = verified_result(row, probe=probe)
            dest = Path(folder) / "out.mp4"
            record = parser._download_once(result, dest)
            self.assertTrue(record["official_hash_match"])
            self.assertEqual(dest.read_bytes(), content)
