"""Regressions for issued inline models and continued official-source discovery."""
import base64
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from original_parser.client import OriginalParser, ParseError, check_url


WORK = "7700000000000000001"
VID = "v03033g10000testsource"
CDN = "https://v3-dy-o.zjcdn.com/"


def source_row(path="source.mp4", quality="original", size=1000):
    return {"main_url": CDN + path, "quality": quality, "size": size,
            "vtype": "mp4", "vwidth": 1920, "vheight": 1080,
            "bitrate": 4000, "file_id": VID}


def model(rows=None):
    return {"status": 10, "video_id": VID, "video_duration": 2,
            "video_list": rows or [], "fallback_api": {"fallback_api":
                f"https://vas-lf-x.snssdk.com/video/fplay/1/{'0' * 32}/{VID}?aid=392139"}}


def detail(rows=None):
    return {"aweme_id": WORK, "video": {"duration": 2000,
            "play_addr": {"uri": VID, "data_size": 500},
            "video_model": json.dumps(model(rows))}}


def payload(rows):
    return {"code": 0, "video_info": {"code": 0, "data": model(rows)}}


class Raw(io.BytesIO):
    def read(self, size=-1, **kwargs):
        return super().read(size)


class RangeResponse:
    def __init__(self, size=1000, status=206):
        self.status_code = status
        self.headers = {"Content-Range": f"bytes 0-15/{size}"}
        self.raw = Raw(b"\x00\x00\x00\x10ftypisom0000")
        self.url = CDN + "default.mp4"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.raw.close()


class SourcePipelineTests(unittest.TestCase):
    def test_default_quality_never_uses_app_download_rendition(self):
        work = detail()
        work["video"]["play_addr"]["data_size"] = 38950569
        work["video"]["download_addr"] = {
            "data_size": 35021403,
            "url_list": [CDN + "video/tos/cn/tos-cn-ve-15/download.mp4?ratio=default"],
        }
        normal = payload([source_row(path="video/tos/cn/tos-cn-ve-15/download.mp4", quality="source")])
        with tempfile.TemporaryDirectory() as folder, \
                OriginalParser(auto_guest=False, parse_attempts=1,
                               cache_dir=Path(folder)) as parser, \
                patch.object(parser, "detail", return_value=work), \
                patch.object(parser, "_read_catalog", return_value=normal), \
                patch.object(parser, "_get") as get:
            with self.assertRaises(ParseError) as caught:
                parser.parse(WORK, with_probe=False)
        self.assertEqual(caught.exception.code, "source_unavailable")
        get.assert_not_called()

    def test_source_rows_in_transcode_bucket_are_rejected(self):
        row = source_row(path="video/tos/cn/tos-cn-ve-51/source.mp4",
                         quality="source")
        with OriginalParser(auto_guest=False) as parser:
            with self.assertRaises(ParseError) as caught:
                parser._source_candidates(payload([row]), VID)
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_source_rows_in_original_bucket_are_accepted(self):
        row = source_row(path="video/tos/cn/tos-cn-v-0051/source.mp4",
                         quality="source")
        with OriginalParser(auto_guest=False) as parser:
            _, candidates = parser._source_candidates(payload([row]), VID)
        self.assertEqual(candidates[0]["official_quality"], "source")
        self.assertIn("/tos-cn-v-0051/", candidates[0]["url"])

    def test_source_quality_never_returns_original_or_scans_fid_pages(self):
        work = detail()
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=work), \
                patch.object(parser, "_read_catalog",
                             return_value=payload([source_row(quality="original")])), \
                patch.object(parser, "_internal_fid_catalog_urls",
                             side_effect=AssertionError("unexpected fid scan")), \
                patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
            with self.assertRaises(ParseError) as caught:
                parser.parse(WORK, with_probe=False, prefer_quality="source")
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_internal_fid_enumeration_requires_issued_hex_fid_list(self):
        work = detail()
        model = json.loads(work["video"]["video_model"])
        issued = model["fallback_api"]["fallback_api"]
        with OriginalParser(auto_guest=False) as parser:
            self.assertEqual(parser._internal_fid_catalog_urls(model), [])
            model["fallback_api"]["fallback_api"] = issued + "&force_fids=old"
            self.assertEqual(parser._internal_fid_catalog_urls(model), [])
            fids = "84e0;cb35;5e63;b178;ac3c;b022;59c5;911b"
            model["fallback_api"]["fallback_api"] = (issued + "&force_fids=old&force_fids=" +
                                                     base64.b64encode(fids.encode()).decode())
            self.assertEqual(len(parser._internal_fid_catalog_urls(model)), 2048)
            model["fallback_api"]["fallback_api"] = issued + "&force_fids=" + base64.b64encode(fids.encode()).decode()
            urls = parser._internal_fid_catalog_urls(model)
        self.assertEqual(len(urls), 2048)
        first = parse_qs(urlsplit(urls[0]).query, keep_blank_values=True)
        decoded = base64.b64decode(first["force_fids"][0]).decode("ascii").split(";")
        self.assertEqual((decoded[0], decoded[-1], len(decoded)), ("0000", "001f", 32))
        self.assertEqual(first["aid"], ["392139"])
        self.assertTrue(first["_rticket"][0].isdigit())
        self.assertTrue(first["ts"][0].isdigit())
        self.assertNotEqual(first["_rticket"][0], parse_qs(urlsplit(urls[1]).query)["_rticket"][0])

    def test_internal_fid_enumeration_finds_unlisted_original(self):
        work = detail()
        model = json.loads(work["video"]["video_model"])
        issued = model["fallback_api"]["fallback_api"]
        fids = "84e0;cb35;5e63;b178;ac3c;b022;59c5;911b"
        model["fallback_api"]["fallback_api"] = issued + "&force_fids=" + base64.b64encode(fids.encode()).decode()
        work["video"]["video_model"] = json.dumps(model)
        ordinary = payload([source_row(quality="normal")])
        original = payload([source_row("original.mp4")])
        enum_urls = [issued + "&force_fids=chunk0", issued + "&force_fids=chunk1",
                     issued + "&force_fids=chunk2"]

        def respond(url, *args, **kwargs):
            return original if url == enum_urls[-1] else ordinary

        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_internal_fid_catalog_urls", return_value=enum_urls), \
                patch.object(parser, "_json", side_effect=respond) as request:
            _, candidates = parser.source_streams(work)
        self.assertEqual(candidates[0]["official_quality"], "original")
        self.assertEqual(candidates[0]["url"], CDN + "original.mp4")
        self.assertEqual(request.call_count, 7)
        self.assertIn(enum_urls[-1], [call.args[0] for call in request.call_args_list])

    def test_legacy_fid_page_is_reused_then_narrowed_after_media_validation(self):
        work = detail()
        model = json.loads(work["video"]["video_model"])
        issued = model["fallback_api"]["fallback_api"]
        model["fallback_api"]["fallback_api"] = (issued + "&force_fids=" +
                                                 base64.b64encode(b"84e0;cb35").decode())
        work["video"]["video_model"] = json.dumps(model)
        original = payload([source_row("original.mp4")])
        ordinary = payload([source_row(quality="normal")])

        def respond(url, *args, **kwargs):
            query = parse_qs(urlsplit(url).query)
            fids = base64.b64decode(query["force_fids"][0]).decode("ascii").split(";")
            if len(fids) > 32:
                raise ParseError("upstream_forbidden", "HTTP 444")
            return original if "202f" in fids else ordinary

        with tempfile.TemporaryDirectory() as folder, \
                OriginalParser(auto_guest=False, cache_dir=Path(folder), parse_attempts=1) as parser:
            parser._write_fid_cache({"pages": {WORK: {"page": 4, "chunk": 2048,
                                                     "space": 65536, "checked_at": int(time.time())}}})
            with patch.object(parser, "detail", return_value=work), \
                    patch.object(parser, "_json", side_effect=respond) as request, \
                    patch.object(parser, "probe", return_value={
                        "ok": True, "duration_seconds": 2, "has_video": True, "has_audio": True}):
                self.assertEqual(parser.parse(WORK)["data"]["url"], CDN + "original.mp4")
                self.assertEqual(request.call_count, 2)
                self.assertEqual(list(parser._load_fid_hint_pages(WORK)), [257])
                request.reset_mock()
                result = parser.parse(WORK, with_probe=False, scan_uncached_pages=False)
                self.assertEqual(result["data"]["url"], CDN + "original.mp4")
                request.assert_called_once()
            parser._save_negative(WORK)
            self.assertTrue(parser._load_negative(WORK))
            parser._save_fid_page(WORK, 257)
            self.assertFalse(parser._load_negative(WORK))

    def test_limited_miss_never_scans_or_caches_a_negative_result(self):
        ordinary = payload([source_row(quality="normal")])
        with OriginalParser(auto_guest=False, parse_attempts=3) as parser, \
                patch.object(parser, "detail", return_value=detail()) as detail_request, \
                patch.object(parser, "_read_catalog", return_value=ordinary) as catalog, \
                patch.object(parser, "_internal_fid_catalog_urls", side_effect=AssertionError("unexpected scan")), \
                patch.object(parser, "_save_negative") as save_negative:
            with self.assertRaises(ParseError) as caught:
                parser.parse(WORK, with_probe=False, scan_uncached_pages=False)
        self.assertEqual(caught.exception.code, "catalog_miss")
        detail_request.assert_called_once_with(WORK)
        self.assertEqual(catalog.call_count, 4)
        save_negative.assert_not_called()

    def test_catalog_scan_timeout_returns_a_bounded_error(self):
        ordinary = payload([source_row(quality="normal")])

        def pages(*_args, **_kwargs):
            yield 0, ordinary, None

        with OriginalParser(auto_guest=False, parse_attempts=1) as parser, \
                patch.object(parser, "_read_catalog", return_value=ordinary), \
                patch.object(parser, "_internal_fid_catalog_urls",
                             return_value=["https://vas-lf-x.snssdk.com/video/fplay/1/page"]), \
                patch.object(parser, "_read_catalogs", side_effect=pages):
            with self.assertRaises(ParseError) as caught:
                next(parser._source_stream_groups(
                    detail(), with_probe=False, scan_timeout_seconds=1e-9))
        self.assertEqual(caught.exception.code, "catalog_timeout")

    def test_negative_cache_short_circuits_parse(self):
        with tempfile.TemporaryDirectory() as folder:
            with OriginalParser(auto_guest=False, cache_dir=Path(folder)) as parser:
                parser._save_negative(WORK, "best")
                with patch.object(parser, "detail") as detail_request:
                    with self.assertRaises(ParseError) as caught:
                        parser.parse(WORK)
                detail_request.assert_not_called()
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_legacy_original_only_negative_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            with OriginalParser(auto_guest=False, cache_dir=Path(folder)) as parser:
                parser._write_fid_cache({"negative": {WORK: int(time.time())}})
                self.assertFalse(parser._load_negative(WORK))

    def test_link_only_retries_an_incomplete_scan_but_stops_after_complete_miss(self):
        ordinary = payload([source_row(quality="normal")])
        original = payload([source_row()])
        empty = payload([{"quality": "normal"}])
        issued = json.loads(detail()["video"]["video_model"])["fallback_api"]["fallback_api"]
        pages = [f"{issued}&force_fids=page{index}" for index in range(3)]
        for incomplete in (False, True):
            page_requests = []

            def fetch(url, *_args, **_kwargs):
                if url in pages:
                    page_requests.append(url)
                    if incomplete and url == pages[0]:
                        return empty if len(page_requests) == 1 else original
                return ordinary

            with self.subTest(incomplete=incomplete), OriginalParser(auto_guest=False, catalog_workers=1) as parser, \
                    patch.object(parser, "detail", return_value=detail()) as get_detail, \
                    patch.object(parser, "_internal_fid_catalog_urls", return_value=pages), \
                    patch.object(parser, "_json", side_effect=fetch):
                if incomplete:
                    self.assertEqual(parser.parse(WORK, with_probe=False)["data"]["url"], CDN + "source.mp4")
                    self.assertEqual(get_detail.call_count, 2)
                    self.assertEqual(page_requests, pages + [pages[0]])
                else:
                    with self.assertRaises(ParseError) as caught:
                        parser.parse(WORK, with_probe=False)
                    self.assertEqual(caught.exception.code, "source_unavailable")
                    get_detail.assert_called_once_with(WORK)
                    self.assertEqual(page_requests, pages)

    def test_link_only_retries_only_unconfirmed_pages_before_refreshing(self):
        work = detail()
        ordinary = payload([source_row(quality="normal")])
        original = payload([source_row()])
        incomplete = payload([{"quality": "normal"}])
        issued = json.loads(work["video"]["video_model"])["fallback_api"]["fallback_api"]
        pages = [f"{issued}&force_fids=chunk{index}" for index in range(6)]

        for initial_fault, needs_refresh in (("incomplete", False), ("network_error", False), ("incomplete", True)):
            visits = []

            def fetch(url, *_args, session=None, **_kwargs):
                if url not in pages:
                    return ordinary
                agent = session.headers["User-Agent"]
                visits.append((agent, url))
                if agent == "fresh-agent":
                    return original if url == pages[0] else ordinary
                if url == pages[-1]:
                    if visits.count((agent, url)) == 1:
                        if initial_fault == "network_error":
                            raise ParseError("network_error", "目录连接中断")
                        return incomplete
                    return ordinary if needs_refresh else original
                return ordinary

            with self.subTest(initial_fault=initial_fault, needs_refresh=needs_refresh), \
                    patch("original_parser.client.cached_guest", return_value=({"ttwid": "visitor"}, "initial-agent")), \
                    OriginalParser(catalog_workers=1, parse_attempts=3) as parser, \
                    patch.object(parser, "detail", return_value=work), \
                    patch.object(parser, "_internal_fid_catalog_urls", return_value=pages), \
                    patch.object(parser, "_json", side_effect=fetch), \
                    patch.object(parser, "_refresh_guest", side_effect=lambda: parser._use_guest(
                        ({"ttwid": "fresh-visitor"}, "fresh-agent"))) as refresh:
                result = parser.parse(WORK, with_probe=False)
                self.assertEqual(result["data"]["url"], CDN + "source.mp4")
                self.assertEqual(refresh.call_count, int(needs_refresh))

            expected = [("initial-agent", page) for page in pages + pages[-1:]]
            if needs_refresh:
                expected.append(("fresh-agent", pages[0]))
            self.assertEqual(visits, expected)

    def test_link_cache_respects_visitor_scope_and_earliest_expiry(self):
        now = 1_796_000_000
        first_visitor = ({"ttwid": "first"}, "test-agent")
        other_visitor = ({"ttwid": "second"}, "test-agent")
        row = source_row(f"source.mp4?expires={now + 120}")
        row["url_expire"] = now + 600
        work = detail([row])
        with tempfile.TemporaryDirectory() as folder, \
                patch("original_parser.client.cached_guest", return_value=first_visitor) as guest, \
                patch("original_parser.client.time.time", return_value=now) as clock, \
                patch.object(OriginalParser, "detail", return_value=work) as get_detail:
            def link():
                with OriginalParser(cache_dir=Path(folder)) as parser:
                    return parser.parse(WORK, with_probe=False)["data"]["url"]

            self.assertEqual(link(), row["main_url"])
            clock.return_value = now + 59
            self.assertEqual(link(), row["main_url"])
            get_detail.assert_called_once_with(WORK)

            guest.return_value = other_visitor
            self.assertEqual(link(), row["main_url"])
            guest.return_value = first_visitor
            clock.return_value = now + 60
            self.assertEqual(link(), row["main_url"])
            self.assertEqual(get_detail.call_count, 3)

    def test_parse_saves_successful_catalog_page(self):
        candidate = {"url": CDN + "original.mp4", "urls": [CDN + "original.mp4"],
                     "quality": "source", "level": "原画", "official_quality": "original",
                     "size": 1000, "source_evidence": "official_quality",
                     "width": 1920, "height": 1080, "bit_rate": 4000, "codec": "avc1",
                     "fps": 30, "file_hash": None, "file_id": VID,
                     "expires_at": None, "duration_seconds": 2, "_catalog_page": 4}

        def available(_detail):
            yield {}, [dict(candidate)]

        with tempfile.TemporaryDirectory() as folder:
            with OriginalParser(auto_guest=False, parse_attempts=1,
                                 cache_dir=Path(folder)) as parser, \
                    patch.object(parser, "detail", return_value=detail()), \
                    patch.object(parser, "_source_stream_groups",
                                 side_effect=[available(None)]), \
                    patch.object(parser, "probe", return_value={
                        "ok": True, "duration_seconds": 2,
                        "has_video": True, "has_audio": True}):
                result = parser.parse(WORK)
            self.assertEqual(list(parser._load_fid_hint_pages(WORK)), [4])
            self.assertNotIn("_catalog_page", result["data"]["video_list"][0])

    def test_source_vid_fast_path_returns_original_before_enumeration(self):
        work = detail()
        original = payload([source_row("original.mp4")])

        def respond(url, *args, **kwargs):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if (query.get("stream_type") == ["source"]
                    and query.get("force_fids") == [base64.b64encode(VID.encode()).decode()]):
                return original
            return payload([source_row(quality="normal")])

        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json", side_effect=respond) as request:
            _, candidates = parser.source_streams(work)
        self.assertEqual(candidates[0]["official_quality"], "original")
        self.assertEqual(candidates[0]["url"], CDN + "original.mp4")
        requested = [parse_qs(urlsplit(call.args[0]).query) for call in request.call_args_list]
        self.assertIn([base64.b64encode(VID.encode()).decode()],
                      [query.get("force_fids") for query in requested])

    def test_internal_fid_enumeration_reads_all_pages(self):
        work = detail()
        model = json.loads(work["video"]["video_model"])
        issued = model["fallback_api"]["fallback_api"]
        model["fallback_api"]["fallback_api"] = (issued + "&force_fids=" +
                                                 base64.b64encode(b"84e0;cb35").decode())
        work["video"]["video_model"] = json.dumps(model)
        ordinary = payload([source_row(quality="normal")])
        enum_urls = [f"{issued}&force_fids=chunk{index}" for index in range(9)]
        with OriginalParser(auto_guest=False, catalog_workers=4) as parser, \
                patch.object(parser, "_internal_fid_catalog_urls", return_value=enum_urls), \
                patch.object(parser, "_json", return_value=ordinary) as request:
            with self.assertRaises(ParseError) as caught:
                parser.source_streams(work)
        self.assertEqual(caught.exception.code, "source_unavailable")
        scanned = [call.args[0] for call in request.call_args_list if call.args[0] in enum_urls]
        self.assertCountEqual(scanned, enum_urls)

    def test_link_only_continues_querying_while_another_page_is_pending(self):
        work = detail()
        issued = json.loads(work["video"]["video_model"])["fallback_api"]["fallback_api"]
        pages = [f"{issued}&force_fids=chunk{index}" for index in range(3)]
        ordinary = payload([source_row(quality="normal")])
        original = payload([source_row()])
        third_page_started = Event()

        def fetch(url, *_args, **_kwargs):
            if url == pages[0] and not third_page_started.wait(5):
                raise AssertionError("third page waited for unrelated first page")
            if url == pages[2]:
                third_page_started.set()
                return original
            return ordinary

        with OriginalParser(auto_guest=False, catalog_workers=2, parse_attempts=1) as parser, \
                patch.object(parser, "detail", return_value=work), \
                patch.object(parser, "_internal_fid_catalog_urls", return_value=pages), \
                patch.object(parser, "_json", side_effect=fetch) as request:
            self.assertEqual(parser.parse(WORK, with_probe=False)["data"]["url"], CDN + "source.mp4")
        scanned = [call.args[0] for call in request.call_args_list if call.args[0] in pages]
        self.assertCountEqual(scanned, pages)

    def test_link_only_redispatches_catalog_original_without_scanning_later_pages(self):
        work = detail()
        issued = json.loads(work["video"]["video_model"])["fallback_api"]["fallback_api"]
        pages = [f"{issued}&force_fids=first", f"{issued}&force_fids=second"]
        ordinary = payload([source_row(quality="normal")])
        missing_address = payload([{**source_row(), "main_url": "", "file_hash": "a" * 32}])
        direct_original = payload([source_row("later.mp4")])
        responses = {pages[0]: missing_address, pages[1]: direct_original}

        def fetch(url, *_args, **_kwargs):
            return responses.get(url, ordinary)

        for dispatch_available in (True, False):
            with self.subTest(dispatch_available=dispatch_available), \
                    OriginalParser(auto_guest=False, catalog_workers=1, parse_attempts=1) as parser, \
                    patch.object(parser, "detail", return_value=work), \
                    patch.object(parser, "_internal_fid_catalog_urls", return_value=pages), \
                    patch.object(parser, "_json", side_effect=fetch) as request, \
                    patch.object(parser, "_dispatch_official_original", return_value=CDN + "renewed.mp4",
                                 side_effect=None if dispatch_available else
                                 ParseError("upstream_error", "分发暂不可用")) as dispatch:
                data = parser.parse(WORK, with_probe=False)["data"]
                self.assertEqual(data["official_quality"], "original")
                self.assertEqual(data["url"], CDN + ("renewed.mp4" if dispatch_available else "later.mp4"))
            dispatch.assert_called_once()
            scanned = [call.args[0] for call in request.call_args_list if call.args[0] in pages]
            self.assertEqual(scanned, pages[:1] if dispatch_available else pages)

    def test_retry_skips_a_completed_empty_scan_with_the_same_catalog_request(self):
        work = detail()
        ordinary = payload([source_row(quality="normal")])
        issued = json.loads(work["video"]["video_model"])["fallback_api"]["fallback_api"]
        for changed_context in (False, True):
            with self.subTest(changed_context=changed_context), \
                    OriginalParser(auto_guest=False, catalog_workers=1, parse_attempts=2) as parser:
                # Timestamps always change. A real change in catalogue context still allows a second scan.
                first = [issued + f"&force_fids=chunk{index}&_rticket=1&ts=1" for index in range(3)]
                second = [issued + f"&force_fids=chunk{index}&_rticket=2&ts=2"
                          + ("&stream_type=source" if changed_context else "") for index in range(3)]
                with patch.object(parser, "detail", return_value=work) as get_detail, \
                        patch.object(parser, "_internal_fid_catalog_urls", side_effect=[first, second]), \
                        patch.object(parser, "_json", return_value=ordinary) as request, \
                        self.assertRaises(ParseError) as caught:
                    parser.parse(WORK)
                self.assertEqual(caught.exception.code, "source_unavailable")
                self.assertEqual(get_detail.call_count, 2)
                scans = [call.args[0] for call in request.call_args_list if "force_fids=chunk" in call.args[0]]
                self.assertEqual(scans, first + (second if changed_context else []))

    def test_downloadable_work_without_declared_original_returns_no_default(self):
        work = detail()
        work["video_control"] = {"allow_download": True}
        normal = payload([source_row(quality="normal")])
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json", return_value=normal), \
                patch.object(parser, "_get") as get:
            with self.assertRaises(ParseError) as caught:
                parser.source_streams(work)
            self.assertEqual(caught.exception.code, "source_unavailable")
            get.assert_not_called()

    def test_checked_original_in_unmodified_issued_catalog(self):
        work = detail()
        m = json.loads(work["video"]["video_model"])
        url = m["fallback_api"]["fallback_api"] + "&v=a%20b&v=c"
        m["fallback_api"]["fallback_api"] = url
        work["video"]["video_model"] = json.dumps(m)
        ordinary = payload([source_row(quality="normal")])
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=work), \
                patch.object(parser, "_internal_fid_catalog_urls", return_value=[url + "&force_fids=chunk"]), \
                patch.object(parser, "_json", side_effect=[ordinary, ordinary, ordinary,
                                                           payload([source_row()])]) as req, \
                patch.object(parser, "probe", return_value={"ok": True, "duration_seconds": 2, "has_audio": True, "has_video": True}) as probe, \
                patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
            result = parser.parse(WORK)["data"]
            self.assertEqual(req.call_args.args[0], url)
            self.assertEqual(req.call_count, 4)
            self.assertEqual(result["official_quality"], "original")
            self.assertEqual(result["source_evidence"], "official_quality")
            probe.assert_called_once()

    def test_issued_catalog_accepts_any_official_aid_and_path(self):
        work = detail()
        model = json.loads(work["video"]["video_model"])
        issued = (f"https://vas-lf-x.douyin.com/video/fplay/2/{'a' * 32}/{VID}"
                  "?aid=1128&stream_type=normal")
        model["fallback_api"]["fallback_api"] = issued
        work["video"]["video_model"] = json.dumps(model)
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json", return_value=payload([source_row()])) as request:
            _, candidates = parser.source_streams(work)
        self.assertEqual(candidates[0]["official_quality"], "original")
        requested = urlsplit(request.call_args.args[0])
        self.assertEqual(requested.netloc, "vas-lf-x.douyin.com")
        self.assertEqual(requested.path, f"/video/fplay/2/{'a' * 32}/{VID}")
        query = parse_qs(requested.query, keep_blank_values=True)
        self.assertEqual(query["aid"], ["1128"])
        self.assertEqual(query["stream_type"], ["normal"])
        self.assertEqual(query["codec_type"], ["5"])
        self.assertEqual(query["force_fids"], ["b3JpZ2luYWw="])

    def test_original_quality_accepts_original_family_bucket(self):
        row = source_row(path="video/tos/cn/tos-cn-v-0051/original.mp4",
                         quality="original")
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json", return_value=payload([row])):
            _, candidates = parser.source_streams(detail())
        self.assertEqual(candidates[0]["official_quality"], "original")
        self.assertIn("/tos-cn-v-0051/", candidates[0]["url"])

    def test_transcodes_and_extra_pc_tracks_never_supply_a_single_original(self):
        normal = payload([source_row(quality="normal")])
        work = detail()
        work["video"].update(bit_rate=[{"play_addr": {"url_list": [CDN + "video.mp4"]}}],
                             bit_rate_audio=[{"play_addr": {"url_list": [CDN + "audio.mp4"]}}])
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=work), \
                patch.object(parser, "_json", return_value=normal), \
                patch.object(parser, "_get") as get:
            with self.assertRaises(ParseError) as caught:
                parser.parse(WORK)
        self.assertEqual(caught.exception.code, "source_unavailable")
        get.assert_not_called()

    def test_issued_catalog_for_other_video_is_rejected(self):
        ordinary = payload([source_row(quality="normal")])
        wrong = payload([source_row()])
        wrong["video_info"]["data"]["video_id"] = "another-video"
        for with_probe in (False, True):
            with self.subTest(with_probe=with_probe), OriginalParser(auto_guest=False) as parser, \
                    patch.object(parser, "detail", return_value=detail()), \
                    patch.object(parser, "_json", side_effect=[ordinary, ordinary, wrong]), \
                    patch.object(parser, "_get", side_effect=AssertionError("unexpected media request")):
                with self.assertRaises(ParseError) as error:
                    parser.parse(WORK, with_probe=with_probe)
                self.assertEqual(error.exception.code, "identity_mismatch")

    def test_inline_original_works_without_fallback_or_extra_request(self):
        row = source_row()
        nested = {"main_url": row.pop("main_url"), "video_meta": row}
        work = detail()
        inline = model([nested])
        del inline["fallback_api"]
        work["video"]["video_model"] = json.dumps(inline)
        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_json") as request:
            _, candidates = parser.source_streams(work)
        self.assertEqual(candidates[0]["official_quality"], "original")
        self.assertEqual(candidates[0]["size"], 1000)
        self.assertEqual(candidates[0]["url"], CDN + "source.mp4")
        request.assert_not_called()

    def test_outer_encryption_and_conflicting_quality_cannot_be_overridden(self):
        cases = [{"encrypt": True}, {"spade_a": "secret"}, {"quality": "normal"}]
        for outer in cases:
            row = {"main_url": CDN + "source.mp4",
                   "video_meta": {**source_row(), "encrypt": 0}, **outer}
            with self.subTest(outer=outer), OriginalParser(auto_guest=False) as parser:
                with self.assertRaises(ParseError):
                    parser._source_candidates(payload([row]), VID)

    def test_model_video_identity_must_match_even_with_original_row(self):
        work = detail([source_row()])
        inline = json.loads(work["video"]["video_model"])
        inline["video_id"] = "another_video"
        work["video"]["video_model"] = inline
        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_json") as request:
            with self.assertRaises(ParseError) as caught:
                parser.source_streams(work)
        self.assertEqual(caught.exception.code, "identity_mismatch")
        request.assert_not_called()

    def test_missing_model_does_not_trigger_default_download(self):
        work = detail()
        del work["video"]["video_model"]
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json") as request, \
                patch.object(parser, "_get") as get:
            with self.assertRaises(ParseError) as caught:
                parser.source_streams(work)
        self.assertEqual(caught.exception.code, "source_unavailable")
        request.assert_not_called()
        get.assert_not_called()

    def test_parse_continues_from_broken_inline_and_first_route_to_second(self):
        responses = [payload([source_row("expired.mp4")]), payload([source_row("valid.mp4")])]
        media = {"ok": True, "duration_seconds": 2, "has_video": True, "has_audio": True}
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail([source_row("inline-expired.mp4")])), \
                patch.object(parser, "_json", side_effect=responses) as request, \
                patch.object(parser, "probe", side_effect=[ParseError("probe_failed", "expired inline"),
                    ParseError("probe_failed", "expired fplay"), media]) as probe:
            result = parser.parse(WORK)
        self.assertEqual(result["data"]["url"], CDN + "valid.mp4")
        self.assertEqual(len(result["data"]["video_list"]), 1)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(probe.call_count, 3)

    def test_failed_exact_url_is_not_probed_again_across_routes(self):
        response = payload([source_row()])
        media = {"ok": True, "duration_seconds": 2, "has_audio": True, "has_video": True}
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail([source_row()])), \
                patch.object(parser, "_json", side_effect=[response, payload([source_row("fresh.mp4")])]), \
                patch.object(parser, "probe", side_effect=[ParseError("probe_failed", "expired"), media]) as probe:
            result = parser.parse(WORK)
        self.assertEqual(result["data"]["url"], CDN + "fresh.mp4")
        self.assertEqual(probe.call_count, 2)

    def test_current_original_identity_can_refresh_without_catalog(self):
        row = {**source_row(), "file_hash": "b" * 32}
        media = {"ok": True, "duration_seconds": 2, "has_audio": True, "has_video": True}
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail([row])), \
                patch.object(parser, "_json", return_value=payload([row])), \
                patch.object(parser, "probe", side_effect=[ParseError("probe_failed", "expired"), media]), \
                patch.object(parser, "_dispatch_official_original", return_value=CDN + "renewed.mp4") as dispatch:
            result = parser.parse(WORK)
        self.assertEqual(result["data"]["url"], CDN + "renewed.mp4")
        self.assertEqual(result["data"]["source_evidence"], "official_quality")
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[0]["file_hash"], "b" * 32)

    def test_original_identity_without_usable_url_can_refresh_without_catalog(self):
        for origin in ("inline", "fallback"):
            for address in ("", "not-a-valid-encoded-url"):
                with self.subTest(origin=origin, address=address):
                    row = {**source_row(), "main_url": address, "file_hash": "b" * 32}
                    inline = [row] if origin == "inline" else []
                    fallback = [row] if origin == "fallback" else [source_row(quality="normal")]
                    with OriginalParser(auto_guest=False) as parser, \
                            patch.object(parser, "detail", return_value=detail(inline)), \
                            patch.object(parser, "_json", return_value=payload(fallback)), \
                            patch.object(parser, "probe", return_value={"ok": True, "duration_seconds": 2, "has_audio": True, "has_video": True}) as probe, \
                            patch.object(parser, "_dispatch_official_original", return_value=CDN + "renewed.mp4") as dispatch:
                        result = parser.parse(WORK)
                    self.assertEqual(result["data"]["url"], CDN + "renewed.mp4")
                    self.assertEqual(result["data"]["source_evidence"], "official_quality")
                    dispatch.assert_called_once()
                    probe.assert_called_once()
                    self.assertEqual(probe.call_args.args[0]["urls"], [CDN + "renewed.mp4"])

    def test_redispatch_skips_non_original_rows_and_invalid_metadata(self):
        cases = ({"quality": "normal"}, {"vtype": "dash"}, {"encrypt": True},
                 {"spade_a": "secret"}, {"encryption_method": "encrypted"},
                 {"size": 0}, {"vwidth": 0}, {"vheight": 0}, {"bitrate": -1})
        for overrides in cases:
            with self.subTest(overrides=overrides), OriginalParser(auto_guest=False) as parser:
                row = {**source_row(), "main_url": "", "file_hash": "b" * 32, **overrides}
                redispatch = []
                with self.assertRaises(ParseError):
                    parser._source_candidates(payload([row]), VID, redispatch_candidates=redispatch)
                self.assertEqual(redispatch, [])
        for key, value in (("video_id", "another-video"), ("status", 2002)):
            with self.subTest(key=key), OriginalParser(auto_guest=False) as parser:
                response = payload([{**source_row(), "main_url": "", "file_hash": "b" * 32}])
                response["video_info"]["data"][key] = value
                redispatch = []
                with self.assertRaises(ParseError):
                    parser._source_candidates(response, VID, redispatch_candidates=redispatch)
                self.assertEqual(redispatch, [])

    def test_inline_playable_candidate_is_preferred_to_identity_without_url(self):
        identity = {**source_row(), "main_url": "", "file_hash": "b" * 32}
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json") as request, \
                patch.object(parser, "_dispatch_official_original") as dispatch:
            _, candidates = parser.source_streams(detail([identity, source_row("ready.mp4")]))
        self.assertEqual([candidate["url"] for candidate in candidates], [CDN + "ready.mp4"])
        request.assert_not_called()
        dispatch.assert_not_called()

    def test_parse_retries_intermittent_catalog_with_fresh_detail(self):
        candidate = {"url": CDN + "original.mp4", "urls": [CDN + "original.mp4"],
                     "quality": "source", "level": "原画", "official_quality": "original",
                     "size": 1000, "source_evidence": "official_quality",
                     "width": 1920, "height": 1080, "bit_rate": 4000, "codec": "avc1",
                     "fps": 30, "file_hash": None, "file_id": VID,
                     "expires_at": None, "duration_seconds": 2}

        def unavailable(_detail):
            raise ParseError("source_unavailable", "目录暂未返回原画")
            yield

        def available(_detail):
            yield {}, [dict(candidate)]

        with OriginalParser(auto_guest=False, parse_attempts=2) as parser, \
                patch.object(parser, "detail", return_value=detail()) as detail_request, \
                patch.object(parser, "_source_stream_groups",
                             side_effect=[unavailable(None), available(None)]), \
                patch.object(parser, "probe", return_value={"ok": True, "duration_seconds": 2,
                                                            "has_video": True, "has_audio": True}) as probe:
            result = parser.parse(WORK)
        self.assertEqual(detail_request.call_count, 2)
        self.assertEqual(result["data"]["url"], CDN + "original.mp4")
        probe.assert_called_once()

    def test_parse_retry_refreshes_auto_guest(self):
        def unavailable(_detail):
            raise ParseError("source_unavailable", "目录暂未返回原画")
            yield

        guest = ({"UIFID_TEMP": "x", "ttwid": "y"}, "test-agent")
        with patch("original_parser.client.cached_guest", return_value=None), \
                patch("original_parser.client.get_guest", return_value=guest) as get_guest, \
                OriginalParser(parse_attempts=2) as parser, \
                patch.object(parser, "detail", return_value=detail()), \
                patch.object(parser, "_source_stream_groups",
                             side_effect=[unavailable(None), unavailable(None)]):
            with self.assertRaises(ParseError):
                parser.parse(WORK)
        self.assertTrue(any(call.kwargs.get("force") is True
                            for call in get_guest.call_args_list))

    def test_parse_stops_after_configured_attempts(self):
        def unavailable(_detail):
            raise ParseError("source_unavailable", "目录暂未返回原画")
            yield

        with OriginalParser(auto_guest=False, parse_attempts=2) as parser, \
                patch.object(parser, "detail", return_value=detail()) as detail_request, \
                patch.object(parser, "_source_stream_groups",
                             side_effect=[unavailable(None), unavailable(None)]) as groups:
            with self.assertRaises(ParseError) as caught:
                parser.parse(WORK)
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertEqual(detail_request.call_count, 2)
        self.assertEqual(groups.call_count, 2)

    def test_dispatch_falls_back_to_next_cdn_line(self):
        record = {"aweme_id": WORK, "video_id": VID, "file_id": VID,
                  "file_hash": "b" * 32, "size": 1000}
        responses = [RangeResponse(status=404), RangeResponse(status=206, size=1000)]
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_get", side_effect=responses) as get:
            url = parser._dispatch_official_original(record)
        self.assertEqual(url, CDN + "default.mp4")
        self.assertEqual([parse_qs(urlsplit(call.args[0]).query)["line"][0]
                          for call in get.call_args_list], ["0", "1"])

    def test_media_throttling_stops_routes_and_preserves_error(self):
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "detail", return_value=detail([source_row()])), \
                patch.object(parser, "_json") as request, \
                patch.object(parser, "_get", return_value=RangeResponse(status=429)) as get:
            with self.assertRaises(ParseError) as caught:
                parser.parse(WORK)
        self.assertEqual(caught.exception.code, "upstream_rate_limited")
        request.assert_not_called()
        get.assert_called_once()

    def test_media_accepts_new_cdn_without_domain_allowlist(self):
        for url in (CDN + "source.mp4", "https://new-media.example/source.mp4"):
            with self.subTest(url=url), OriginalParser(auto_guest=False) as parser:
                self.assertEqual(check_url(url), url)
                _, candidates = parser._source_candidates(payload([{**source_row(), "main_url": url}]), VID)
                self.assertEqual(candidates[0]["url"], url)
        for url in ("file:///source.mp4", "https:///source.mp4", "https://user:password@media.example/source.mp4"):
            with self.subTest(url=url), self.assertRaises(ParseError):
                check_url(url)


if __name__ == "__main__":
    unittest.main()
