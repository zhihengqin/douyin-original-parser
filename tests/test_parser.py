import concurrent.futures
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from original_parser import guest
from original_parser.client import (OriginalParser, ParseError, id_from_url, load_credentials,
                                    require_original_link, signed_headers, signed_query)
from original_parser.codec import decode_url
from original_parser.media import inspect_mp4


FIXTURE = json.loads((Path(__file__).parent / "codec_vector.json").read_text(encoding="utf-8"))
AWEME = "7685326449011608873"
VID = "v03033g10000dajrmtvog65gsbhbphj0"


def box(kind, data):
    return struct.pack(">I4s", len(data) + 8, kind) + data


def mp4(audio=True):
    mvhd = bytearray(100)
    struct.pack_into(">II", mvhd, 12, 1000, 2000)

    def track(kind, codec, dims):
        tkhd = bytearray(84)
        struct.pack_into(">II", tkhd, 76, dims[0] * 65536, dims[1] * 65536)
        hdlr = bytes(8) + kind + bytes(12)
        stsd = bytes(4) + struct.pack(">I", 1) + box(codec, bytes(32))
        return box(b"trak", box(b"tkhd", tkhd) + box(b"mdia", box(b"hdlr", hdlr)
                   + box(b"minf", box(b"stbl", box(b"stsd", stsd)))))

    moov = box(b"mvhd", mvhd) + track(b"vide", b"avc1", (1920, 1080))
    if audio:
        moov += track(b"soun", b"mp4a", (0, 0))
    return box(b"ftyp", b"isom" + bytes(12)) + box(b"mdat", bytes(2048)) + box(b"moov", moov)


def verified_result(candidate, **overrides):
    url = candidate["urls"][0]
    row = {"url": url, "quality": "source", "official_quality": "original",
           "source_evidence": "official_quality", **candidate}
    return {"code": 0, "data": {
        "aweme_id": AWEME, "url": url, "video_list": [row], "quality": row["quality"],
        "source_selected": True, "fallback_used": False, "official_quality": row["official_quality"],
        "source_evidence": row["source_evidence"], "probe": {"ok": True, "has_audio": True, "has_video": True},
        **overrides,
    }}


class Raw(io.BytesIO):
    def read(self, size=-1, **_):
        return super().read(size)


class Response:
    def __init__(self, body, *, status=200, headers=None, url=FIXTURE["decoded_url"]):
        self.body, self.status_code = body, status
        self.raw = Raw(body)
        self.headers = headers or {}
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.raw.close()

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


def payload():
    row = {"quality": "original", "vtype": "mp4", "size": 61314387,
           "vwidth": 1920, "vheight": 1080, "bitrate": 2800574,
           "file_hash": "3392768053d7ba907f0551218347f768", "main_url": FIXTURE["encoded_url"]}
    return {"code": 0, "video_info": {"code": 0, "data": {
        "status": 10, "video_id": VID, "key_seed": FIXTURE["key_seed"],
        "video_duration": 175.148, "video_list": {"video_1": row}}}}


def detail():
    return {"aweme_id": AWEME, "video": {"play_addr": {"uri": VID}, "video_model": json.dumps({
        "video_id": VID, "fallback_api": {"fallback_api":
            f"https://vas-lf-x.snssdk.com/video/fplay/1/{'0' * 32}/{VID}?aid=392139&stream_type=normal"}
    })}}


class CodecTests(unittest.TestCase):
    def test_official_captured_vector(self):
        self.assertEqual(decode_url(FIXTURE["encoded_url"], FIXTURE["key_seed"]), FIXTURE["decoded_url"])

    def test_plain_and_base64_urls(self):
        url = FIXTURE["decoded_url"]
        self.assertEqual(decode_url(url, ""), url)
        self.assertEqual(decode_url(FIXTURE["encoded_url"], FIXTURE["key_seed"]), url)

    def test_invalid_seed_header_and_padding(self):
        for value in ("", "not-base64", FIXTURE["encoded_url"][:-4]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode_url(value, FIXTURE["key_seed"])


class GuestTests(unittest.TestCase):
    def setUp(self):
        guest._expires_at = 0

    def test_signature_headers_use_same_timestamp(self):
        with patch("original_parser.client.time.time", side_effect=[1000, 1001]):
            query = signed_query({"aweme_id": AWEME}, {"UIFID_TEMP": "visitor", "s_v_web_id": "fp"})
            headers = signed_headers(query)
        self.assertEqual(parse_qs(query)["timestamp"], ["1000"])
        self.assertEqual(headers["x-secsdk-web-expire"], "1000")

    def test_first_detail_initializes_guest_and_signs(self):
        credentials = ({"UIFID_TEMP": "visitor", "ttwid": "test"}, "test-agent")
        response = Response(json.dumps({"aweme_detail": detail()}).encode())
        with patch("original_parser.client.cached_guest", return_value=None), \
                patch("original_parser.client.get_guest", return_value=credentials), \
                OriginalParser() as parser, patch.object(parser, "_get", return_value=response):
            self.assertEqual(parser.detail(AWEME)["aweme_id"], AWEME)
        self.assertEqual(parser.user_agent, "test-agent")

    def test_detail_falls_back_to_gateway_when_web_detail_unavailable(self):
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_detail_once",
                             side_effect=ParseError("detail_unavailable", "filtered")), \
                patch.object(parser, "_detail_gateway_once",
                             return_value=detail()) as gateway:
            self.assertEqual(parser.detail(AWEME)["aweme_id"], AWEME)
        gateway.assert_called_once_with(AWEME)

    def test_detail_falls_back_to_gateway_when_web_detail_forbidden(self):
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_detail_once",
                             side_effect=ParseError("upstream_forbidden", "HTTP 403")), \
                patch.object(parser, "_detail_gateway_once",
                             return_value=detail()) as gateway:
            self.assertEqual(parser.detail(AWEME)["aweme_id"], AWEME)
        gateway.assert_called_once_with(AWEME)

    def test_rejected_cached_guest_refreshes_once(self):
        old = ({"UIFID_TEMP": "old"}, "old-agent")
        new = ({"UIFID_TEMP": "new"}, "new-agent")
        with patch("original_parser.client.cached_guest", return_value=old), \
                patch("original_parser.client.get_guest", return_value=new) as earn, \
                OriginalParser() as parser, patch.object(parser, "_get", side_effect=[
                    ParseError("credentials_rejected", "rejected"),
                    Response(json.dumps({"aweme_detail": detail()}).encode())]):
            self.assertEqual(parser.detail(AWEME)["aweme_id"], AWEME)
        earn.assert_called_once_with(rejected=old[0])

    def test_concurrent_guest_initialization_is_shared(self):
        with patch.object(guest, "_earn_guest", return_value={"UIFID_TEMP": "shared", "ttwid": "guest"}) as earn:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                rows = list(pool.map(lambda _: guest.get_guest(), range(6)))
            self.assertTrue(all(cookies["UIFID_TEMP"] == "shared" for cookies, _ in rows))
            earn.assert_called_once_with(force=False)

    def test_credentials_json_preserves_user_agent(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "credentials.json"
            path.write_text(json.dumps({"cookies": {"UIFID_TEMP": "guest"}, "user_agent": "custom"}), encoding="utf-8")
            self.assertEqual(load_credentials(path), ({"UIFID_TEMP": "guest"}, "custom"))


class ParserTests(unittest.TestCase):
    def test_transcode_url_cannot_be_returned_as_original(self):
        url = FIXTURE["decoded_url"].replace("tos-cn-v-0000c2287",
                                             "tos-cn-ve-51")
        result = verified_result({"urls": [url], "size": 1000})
        with self.assertRaises(ParseError) as caught:
            require_original_link(result)
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_link_id_and_host_boundary(self):
        with OriginalParser(auto_guest=False) as parser:
            for value in (AWEME, f"https://www.douyin.com/video/{AWEME}",
                          f"复制打开抖音 https://www.douyin.com/?modal_id={AWEME}。"):
                self.assertEqual(parser.resolve_id(value), AWEME)
        for url in (f"https://douyin.com.evil.test/video/{AWEME}",
                    f"https://evil.test/douyin.com/video/{AWEME}",
                    f"https://user:pass@www.douyin.com/video/{AWEME}"):
            with self.subTest(url=url), self.assertRaises(ParseError):
                id_from_url(url)

    def test_source_selection_and_decoding(self):
        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_json", return_value=payload()) as call:
            _, candidates = parser.source_streams(detail())
        self.assertEqual(candidates[0]["url"], FIXTURE["decoded_url"])
        query = parse_qs(urlsplit(call.call_args.args[0]).query)
        self.assertEqual(query["stream_type"], ["normal"])
        self.assertEqual(query["force_fids"], ["b3JpZ2luYWw="])
        self.assertEqual(query["codec_type"], ["5"])

    def test_original_selection_preserves_issued_context(self):
        item = detail()
        model = json.loads(item["video"]["video_model"])
        issued = model["fallback_api"]["fallback_api"] + "&codec_type=1&force_fids=old&logo_type=watermarked&vquality=&imp=a&imp=b"
        model["fallback_api"]["fallback_api"] = issued
        item["video"]["video_model"] = json.dumps(model)
        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_json", return_value=payload()) as call:
            parser.source_streams(item)
        requested = urlsplit(call.call_args.args[0])
        query = parse_qs(requested.query, keep_blank_values=True)
        self.assertEqual((requested.scheme, requested.netloc, requested.path),
                         (urlsplit(issued).scheme, urlsplit(issued).netloc, urlsplit(issued).path))
        self.assertNotIn("logo_type", query)
        self.assertEqual(query["vquality"], [""])
        self.assertEqual(query["imp"], ["a", "b"])

    def test_original_selection_can_fall_back_once_to_source(self):
        normal = payload()
        normal["video_info"]["data"]["video_list"]["video_1"]["quality"] = "normal"
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_json", side_effect=[normal, payload()]) as call:
            _, candidates = parser.source_streams(detail())
        self.assertEqual(candidates[0]["official_quality"], "original")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(parse_qs(urlsplit(call.call_args.args[0]).query)["stream_type"], ["source"])

    def test_normal_only_response_is_rejected(self):
        response = payload()
        response["video_info"]["data"]["video_list"]["video_1"]["quality"] = "normal"
        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_json", return_value=response) as request:
            with self.assertRaises(ParseError) as caught:
                parser.source_streams(detail())
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertIn("未返回 quality=original", str(caught.exception))
        self.assertEqual(request.call_count, 4)

    def test_wrong_video_identity_is_rejected(self):
        wrong = payload()
        wrong["video_info"]["data"]["video_id"] = "another-video"
        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_json", return_value=wrong):
            with self.assertRaises(ParseError) as caught:
                parser.source_streams(detail())
        self.assertEqual(caught.exception.code, "identity_mismatch")

    def test_encrypted_or_split_rows_are_rejected(self):
        for fields in ({"encrypt": True}, {"spade_a": "secret"}, {"vtype": "dash"}):
            response = payload()
            response["video_info"]["data"]["video_list"]["video_1"].update(fields)
            with self.subTest(fields=fields), OriginalParser(auto_guest=False) as parser:
                with self.assertRaises(ParseError):
                    parser._source_candidates(response, VID)

    def test_probe_requires_complete_audio_video(self):
        content = mp4(audio=False)
        candidate = {"urls": [FIXTURE["decoded_url"]], "size": len(content)}

        def get(url, *, headers=None):
            lo, hi = map(int, headers["Range"][6:].split("-"))
            return Response(content[lo:hi + 1], status=206, url=url,
                            headers={"Content-Range": f"bytes {lo}-{hi}/{len(content)}"})

        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_get", side_effect=get):
            with self.assertRaises(ParseError) as caught:
                parser.probe(candidate)
        self.assertEqual(caught.exception.code, "incomplete_media")

    def test_download_refuses_existing_file(self):
        result = verified_result({"urls": [FIXTURE["decoded_url"]], "size": len(mp4())})
        with tempfile.TemporaryDirectory() as folder, OriginalParser(auto_guest=False) as parser:
            target = Path(folder) / "original.mp4"
            target.write_bytes(b"existing")
            with self.assertRaises(ParseError) as caught:
                parser.download(result, target)
            self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(caught.exception.code, "file_exists")


class ContainerProbeTests(unittest.TestCase):
    def test_probe_reads_tail_headers_and_metadata_together(self):
        short = mp4()
        mdat_start = short.index(b"mdat") - 4
        old_moov_start = short.index(b"moov") - 4
        payload = box(b"mdat", bytes(32 * 1024))
        content = short[:mdat_start] + payload + short[old_moov_start:]
        moov_start = mdat_start + len(payload)
        ranges = []

        def get(url, *, headers):
            lo, hi = map(int, headers["Range"][6:].split("-"))
            ranges.append((lo, hi))
            return Response(content[lo:hi + 1], status=206, url=url,
                            headers={"Content-Range": f"bytes {lo}-{hi}/{len(content)}"})

        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_get", side_effect=get):
            probe = parser.probe({"urls": [FIXTURE["decoded_url"]], "size": len(content)})
        self.assertTrue(probe["has_video"] and probe["has_audio"])
        self.assertEqual(len(ranges), 2)
        self.assertLess(ranges[0][1], moov_start)
        self.assertEqual(ranges[1], (moov_start, len(content) - 1))

    def test_probe_backfills_geometry_for_unlabelled_original(self):
        content = mp4()
        candidate = {"urls": [FIXTURE["decoded_url"]], "size": len(content)}

        def get(url, *, headers=None):
            lo, hi = map(int, headers["Range"][6:].split("-"))
            return Response(content[lo:hi + 1], status=206, url=url,
                            headers={"Content-Range": f"bytes {lo}-{hi}/{len(content)}"})

        with OriginalParser(auto_guest=False) as parser, patch.object(parser, "_get", side_effect=get):
            probe = parser.probe(candidate)
        self.assertEqual((candidate["width"], candidate["height"]), (1920, 1080))
        self.assertEqual(probe["duration_seconds"], 2)


class MediaTests(unittest.TestCase):
    def test_tail_metadata(self):
        content = mp4()
        media = inspect_mp4(lambda offset, count: content[offset:offset + count], len(content))
        self.assertTrue(media["has_video"])
        self.assertTrue(media["has_audio"])

    def test_truncated_box(self):
        with self.assertRaises(ValueError):
            inspect_mp4(lambda offset, count: b"", 100)


if __name__ == "__main__":
    unittest.main()
