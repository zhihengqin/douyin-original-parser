import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import parse_links
from original_parser import ParseError, cli


WORK = "7700000000000000001"
LINK = f"https://www.douyin.com/video/{WORK}"
MEDIA_URL = "https://media.invalid/file.mp4"
SIGNED_PATH = ("https://v11-qingtao.douyinvod.com/"
               "0123456789abcdef0123456789abcdef/6b0e8be7/video/tos/cn/tos-cn-v-0051-ce/example/")
ISSUED_URL = SIGNED_PATH + "?a=392139&ft=example&mime_type=video_mp4&rc=abc%3D&l=example"
COMPACT_URL = SIGNED_PATH + "?mime_type=video_mp4"


def original_result(evidence="official_quality", *, url=MEDIA_URL):
    row = {"url": url, "urls": [url], "size": 1024, "width": 1280, "height": 720,
           "source_evidence": evidence, "official_quality": "original", "quality": "source",
           "file_hash": "abcdef0123456789abcdef0123456789"}
    return {"code": 0, "data": {**row, "aweme_id": WORK, "source_selected": True, "fallback_used": False,
                                "desc": "test", "author": "author", "level": "原画", "size_bytes": 1024,
                                "duration_seconds": 2.0, "video_list": [row],
                                "probe": {"ok": True, "actual_size": 1024, "has_video": True, "has_audio": True,
                                          "duration_seconds": 2.0, "tracks": [{"type": "vide", "width": 1280,
                                                                               "height": 720}, {"type": "soun"}]}}}


class BatchCLITests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.output = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "output"
        stack.enter_context(patch.multiple(parse_links, OUTPUT_DIR=self.output, DOWNLOAD=False,
                                           COOKIE_FILE=None, WORKERS=1))
        self.stdout = stack.enter_context(redirect_stdout(io.StringIO()))
        self.stderr = stack.enter_context(redirect_stderr(io.StringIO()))
        self.factory = stack.enter_context(patch.object(parse_links, "OriginalParser"))
        self.parser = self.factory.return_value.__enter__.return_value

    def test_same_work_returns_a_link_for_each_input_with_one_lookup(self):
        result = original_result(url=ISSUED_URL)
        result["data"]["probe"] = None
        self.parser.parse.return_value = result
        self.assertEqual(parse_links.main([LINK, WORK]), 0)
        self.parser.parse.assert_called_once_with(LINK, with_probe=False, scan_uncached_pages=False)
        self.assertTrue(self.factory.call_args.kwargs["auto_guest"])
        self.assertEqual(self.stdout.getvalue().splitlines(), [COMPACT_URL, COMPACT_URL])
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertFalse(self.output.exists())

    def test_unverified_playback_fails_even_with_download_enabled(self):
        self.parser.parse.return_value = original_result("official_web_pc_bitrate")
        with patch.object(parse_links, "DOWNLOAD", True):
            self.assertEqual(parse_links.main([LINK]), 2)
        self.parser.download.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertIn(WORK, self.stderr.getvalue())
        self.assertIn("source_unavailable", self.stderr.getvalue())

    def test_mixed_batch_keeps_going_without_echoing_the_signed_url(self):
        first = "https://v.douyin.com/example/?token=private"
        self.parser.parse.side_effect = [ParseError("network_error", f"cannot read {first}"), original_result()]
        self.assertEqual(parse_links.main(["--quick", first, LINK]), 2)
        self.parser.parse.assert_called_with(LINK, with_probe=False, scan_uncached_pages=False)
        self.assertEqual(self.stdout.getvalue().splitlines(), [MEDIA_URL])
        self.assertIn("第 1 个输入", self.stderr.getvalue())
        self.assertNotIn("private", self.stderr.getvalue())
        self.assertFalse(self.output.exists())

    def test_fresh_bypasses_saved_success_and_negative_results(self):
        self.parser.parse.return_value = original_result()
        self.assertEqual(parse_links.main(["--fresh", LINK]), 0)
        self.parser.parse.assert_called_once_with(
            LINK, with_probe=False, scan_uncached_pages=False, ignore_negative_cache=True)

    def test_misses_wait_until_the_fast_batch_finishes_before_fid_scan(self):
        other_work = "7700000000000000002"
        other_link = f"https://www.douyin.com/video/{other_work}"
        self.parser.parse.side_effect = [
            ParseError("catalog_miss", "fast lookup missed"),
            original_result(),
            original_result(),
        ]
        self.assertEqual(parse_links.main(["--workers", "1", LINK, other_link]), 0)
        calls = self.parser.parse.call_args_list
        self.assertEqual([call.args[0] for call in calls], [LINK, other_link, LINK])
        self.assertEqual([call.kwargs["scan_uncached_pages"] for call in calls],
                         [False, False, True])
        self.assertEqual(self.stdout.getvalue().splitlines(), [MEDIA_URL, MEDIA_URL])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_quick_mode_never_runs_the_deferred_fid_scan(self):
        self.parser.parse.side_effect = ParseError("catalog_miss", "fast lookup missed")
        self.assertEqual(parse_links.main(["--quick", LINK]), 2)
        self.parser.parse.assert_called_once_with(
            LINK, with_probe=False, scan_uncached_pages=False)
        self.assertIn("catalog_miss", self.stderr.getvalue())

    def test_download_prints_only_the_written_file_path(self):
        self.parser.parse.return_value = original_result()
        target = self.output / f"{WORK}_source.mp4"
        self.parser.download.return_value = {"path": str(target), "bytes": 1024}
        with patch.object(parse_links, "DOWNLOAD", True):
            self.assertEqual(parse_links.main([LINK]), 0)
        self.parser.parse.assert_called_once_with(LINK, with_probe=True, scan_uncached_pages=False)
        self.parser.download.assert_called_once_with(self.parser.parse.return_value, target)
        self.assertEqual(self.stdout.getvalue().splitlines(), [str(target)])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_removed_retry_flag_is_rejected_without_side_effects(self):
        self.assertEqual(parse_links.main(["--retry-pending"]), 2)
        self.factory.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.stdout.getvalue(), "")


class SingleOriginalCLITests(unittest.TestCase):
    def test_legacy_split_result_is_neither_printed_saved_nor_downloaded(self):
        result = original_result()
        result["data"].update(dash_mux_required=True, audio_url="https://media.invalid/audio-only.mp4")
        with tempfile.TemporaryDirectory() as folder, patch.object(cli, "OriginalParser") as factory, \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            parser = factory.return_value.__enter__.return_value
            parser.parse.return_value = result
            target = Path(folder) / "result.json"
            status = cli.main([LINK, "--json", str(target), "--download", str(target.with_suffix(".mp4"))])
            self.assertEqual(status, 2)
            self.assertEqual(output.getvalue(), "")
            self.assertIsNone(json.loads(errors.getvalue())["data"])
            parser.download.assert_not_called()
            self.assertFalse(target.exists())

    def test_known_identity_detail_is_in_explicit_json_and_stdout_contains_just_url(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(cli, "OriginalParser") as factory, \
                redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()):
            parser = factory.return_value.__enter__.return_value
            result = original_result(url=ISSUED_URL)
            result["data"]["probe"] = None
            parser.parse.return_value = result
            target = Path(folder) / "result.json"
            self.assertEqual(cli.main([LINK, "--json", str(target)]), 0)
            parser.parse.assert_called_once_with(LINK, with_probe=False, prefer_quality="best")
            self.assertEqual(output.getvalue().splitlines(), [COMPACT_URL])
            saved = json.loads(target.read_text(encoding="utf-8"))["data"]
            self.assertEqual(saved["url"], COMPACT_URL)
            self.assertEqual(saved["video_list"][0]["url"], COMPACT_URL)
            self.assertEqual(saved["video_list"][0]["urls"], [COMPACT_URL])
            self.assertEqual(saved["source_evidence"], "official_quality")
            self.assertEqual(result["data"]["url"], ISSUED_URL)
            self.assertEqual(result["data"]["video_list"][0]["urls"], [ISSUED_URL])

    def test_removed_switches_cannot_skip_single_file_checks(self):
        for flag in ("--no-probe", "--allow-source-candidate"):
            with self.subTest(flag=flag), patch.object(cli, "OriginalParser") as factory, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                cli.main([LINK, flag])
            self.assertEqual(exc.exception.code, 2)
            factory.assert_not_called()
