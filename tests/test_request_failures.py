"""Regression checks for upstream restriction reporting and request reduction."""

import io
import ssl
import unittest
from unittest.mock import patch

import requests

from original_parser import client
from original_parser.client import OriginalParser, ParseError, resolve_id_local


AWEME = "7689381368630906122"
VIDEO_URL = f"https://www.douyin.com/video/{AWEME}"


class RawBody(io.BytesIO):
    def read(self, size=-1, **_):
        return super().read(size)


class HttpResponse:
    def __init__(self, status, body):
        self.status_code = status
        self.body = body
        self.raw = RawBody(body)
        self.headers = {"Content-Type": "application/json"}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.raw.close()
        self.closed = True

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


class RequestFailureTests(unittest.TestCase):
    def test_connection_failure_names_the_stage_without_exposing_the_request(self):
        failure = requests.ConnectionError("private request data")
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser.session, "get", side_effect=failure):
            for stage in ("作品详情接口", "网页原样播放目录"):
                with self.subTest(stage=stage), self.assertRaises(ParseError) as caught:
                    parser._json("https://example.org/", stage=stage)
                self.assertEqual(caught.exception.code, "network_error")
                self.assertIn(stage, str(caught.exception))
                self.assertNotIn("private", str(caught.exception))

    def test_streaming_json_failure_reports_network_error_without_guest_refresh(self):
        # requests can return HTTP 200 before a timeout or broken chunk occurs
        # during iter_content. A partial JSON body is not an empty response.
        for error_type in (requests.ConnectionError, requests.ReadTimeout,
                           requests.exceptions.ChunkedEncodingError):
            with self.subTest(error_type=error_type.__name__), \
                    OriginalParser(cookies={"UIFID_TEMP": "visitor"}) as parser:
                response = HttpResponse(200, b"")
                failure = error_type("private signed URL and credentials")

                def broken_body(_):
                    yield b'{"aweme_detail":'
                    raise failure

                response.iter_content = broken_body
                with patch.object(parser, "_get", return_value=response) as request, \
                        patch.object(client, "get_guest") as refresh:
                    with self.assertRaises(ParseError) as caught:
                        parser.detail(AWEME)
                self.assertEqual(caught.exception.code, "network_error")
                self.assertIs(caught.exception.__cause__, failure)
                self.assertNotIn("private", str(caught.exception))
                self.assertEqual(request.call_count, 1)
                refresh.assert_not_called()
                self.assertTrue(response.closed)

    def test_ssl_failure_is_classified_and_does_not_expose_signed_request(self):
        secret = "token=private-signed-value"
        failure = requests.exceptions.SSLError(
            "HTTPSConnectionPool(host='www.douyin.com', port=443): "
            "Max retries exceeded with url: /aweme/detail/?" + secret +
            " (Caused by SSLError('[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed'))"
        )
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser.session, "get", side_effect=failure) as request:
            with self.assertRaises(ParseError) as caught:
                parser._get("https://www.douyin.com/aweme/detail/?" + secret)
        self.assertEqual(caught.exception.code, "network_tls_error")
        self.assertIn("证书校验失败", str(caught.exception))
        self.assertIn("CA", str(caught.exception))
        self.assertNotIn(secret, str(caught.exception))
        self.assertIs(caught.exception.__cause__, failure)
        request.assert_called_once()

    def test_streaming_ssl_failure_keeps_tls_code_and_closes_response(self):
        response = HttpResponse(200, b"")
        failure = requests.exceptions.SSLError(
            "[SSL: WRONG_VERSION_NUMBER] wrong version number; token=private-signed-value"
        )

        def broken_body(_):
            yield b'{"aweme_detail":'
            raise failure

        response.iter_content = broken_body
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser, "_get", return_value=response) as request:
            with self.assertRaises(ParseError) as caught:
                parser._json(client.DETAIL_URL, stage="作品详情接口")
        self.assertEqual(caught.exception.code, "network_tls_error")
        self.assertIn("TLS 协议与代理或对端不匹配", str(caught.exception))
        self.assertNotIn("private-signed-value", str(caught.exception))
        self.assertIs(caught.exception.__cause__, failure)
        self.assertEqual(request.call_count, 1)
        self.assertTrue(response.closed)

    def test_direct_ssl_error_is_classified_at_connection_boundary(self):
        secret = "token=private-signed-value"
        failure = ssl.SSLError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        with OriginalParser(auto_guest=False) as parser, \
                patch.object(parser.session, "get", side_effect=failure) as request:
            with self.assertRaises(ParseError) as caught:
                parser._get("https://www.douyin.com/aweme/detail/?" + secret)
        self.assertEqual(caught.exception.code, "network_tls_error")
        self.assertIn("证书校验失败", str(caught.exception))
        self.assertNotIn(secret, str(caught.exception))
        self.assertIs(caught.exception.__cause__, failure)
        request.assert_called_once()

    def test_upstream_http_failures_keep_distinct_circuit_breaker_codes(self):
        cases = (
            (200, b"", "upstream_empty_response"),
            (200, b" \r\n", "upstream_empty_response"),
            (200, b"<html>unavailable</html>", "upstream_non_json"),
            (403, b"Forbidden", "upstream_forbidden"),
            (403, b"Blocked by ArgusSecurityPlugin Uifid Not Found", "credentials_required"),
            (403, b"Blocked by ArgusSecurityPlugin Signature Not Found", "credentials_rejected"),
            (429, b"", "upstream_rate_limited"),
            (444, b"", "upstream_forbidden"),
        )
        for status, body, code in cases:
            with self.subTest(status=status, code=code), OriginalParser(auto_guest=False) as parser:
                response = HttpResponse(status, body)
                with patch.object(parser, "_get", return_value=response) as request:
                    with self.assertRaises(ParseError) as caught:
                        parser._json(client.DETAIL_URL, stage="作品详情接口")
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(request.call_count, 1)
                self.assertTrue(response.closed)

    def test_http_mode_uses_one_detail_request_without_refreshing_cached_or_new_guest(self):
        credentials = ({"UIFID_TEMP": "test-visitor", "ttwid": "test-ttwid"}, "test-user-agent")
        for has_cached_guest in (False, True):
            with self.subTest(has_cached_guest=has_cached_guest), \
                    patch.object(client, "cached_guest", return_value=credentials if has_cached_guest else None), \
                    patch.object(client, "get_guest", return_value=credentials) as get_guest:
                with OriginalParser(refresh_guest_on_rejection=False) as parser, \
                        patch.object(parser, "_get", return_value=HttpResponse(200, b"")) as request:
                    with self.assertRaises(ParseError) as caught:
                        parser.detail(AWEME)
                    self.assertEqual(caught.exception.code, "upstream_empty_response")
                    self.assertEqual(request.call_count, 1)
                    self.assertEqual(parser.session.headers["User-Agent"], "test-user-agent")
                    self.assertEqual(parser.session.cookies.get("UIFID_TEMP"), "test-visitor")
                if has_cached_guest:
                    get_guest.assert_not_called()
                else:
                    # Initializing a missing visitor is permitted; refreshing
                    # the same rejected visitor would make an extra request.
                    get_guest.assert_called_once_with()

    def test_known_id_inputs_normalize_locally_and_short_links_remain_deferred(self):
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network access")):
            for text in (AWEME, VIDEO_URL, f"分享作品 {VIDEO_URL}。复制此链接",
                         f"https://www.douyin.com/?modal_id={AWEME}"):
                with self.subTest(text=text):
                    found, url = resolve_id_local(text)
                    self.assertEqual(found, AWEME)
                    self.assertTrue(url.startswith("https://www.douyin.com/"))
            self.assertEqual(resolve_id_local("打开 https://v.douyin.com/example/"),
                             (None, "https://v.douyin.com/example/"))

    def test_local_normalization_rejects_lookalike_hosts_and_embedded_credentials(self):
        bad_urls = (
            f"https://www.douyin.com.evil.example/video/{AWEME}",
            f"https://evil.example/douyin.com/video/{AWEME}",
            f"https://user:password@www.douyin.com/video/{AWEME}",
            f"https://www.douyin.com:9999/video/{AWEME}",
        )
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network access")):
            for url in bad_urls:
                with self.subTest(url=url), self.assertRaises(ParseError) as caught:
                    resolve_id_local("复制打开 " + url)
                self.assertEqual(caught.exception.code, "invalid_url")


if __name__ == "__main__":
    unittest.main()
