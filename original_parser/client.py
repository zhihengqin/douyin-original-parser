"""作品链接 → 官方原画 → 可下载 URL → 实际媒体校验。"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import re
import ssl
import tempfile
import time
from collections.abc import Generator, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from itertools import islice
from pathlib import Path
from threading import RLock
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit, urlunsplit

import requests

from .cache import (LINK_CACHE_TTL, LINK_EXPIRY_MARGIN, cache_root, expiry_seconds,
                    load_recent_link, save_recent_link)
from .codec import decode_url
from .guest import USER_AGENT, UIFID_NAMES, cached_guest, get_guest
from .media import inspect_file, inspect_mp4

DETAIL_URL = "https://www.douyin.com/aweme/v1/web/aweme/detail/"
DETAIL_GATEWAY_URL = "https://api.amemv.com/aweme/v1/aweme/detail/"
DETAIL_GATEWAY_UA = ("Mozilla/5.0 (Linux; Android 13; 2210132C Build/TKQ1.220829.002) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Mobile Safari/537.36")
DETAIL_UA = USER_AGENT
MAX_JSON_BYTES = 8 * 1024 * 1024
MP4_PROBE_BLOCK_BYTES = 4 * 1024
MP4_PROBE_TAIL_BYTES = 512 * 1024
logger = logging.getLogger(__name__)
GUEST_RETRY_CODES = frozenset(("credentials_required", "credentials_rejected",
                               "upstream_empty_response", "upstream_non_json"))
DETAIL_FALLBACK_CODES = frozenset(("detail_unavailable", "upstream_forbidden"))
# requests normally wraps OpenSSL failures in ``requests.exceptions.SSLError``.
# A few response adapters expose the underlying ``ssl.SSLError`` directly,
# especially while reading a streamed body, so keep both in every transport
# boundary below.
_REQUEST_ERRORS = (requests.RequestException, ssl.SSLError)


PLATFORM_HOSTS = ("douyin.com", "iesdouyin.com")
_SIGNED_DOUYIN_TOS_PATH = re.compile(
    r"/[0-9a-fA-F]{32}/[0-9a-fA-F]{8}/video/tos/cn/tos-cn-[^/]+/[^/]+/?"
)
_DOUYIN_TOS_OPTIONAL_PARAMS = frozenset(
    "a ch cr dr er lr net cd cv br bt cs ds ft qs rc btag dy_q l".split()
)
TRANSCODE_BUCKET_PREFIX = "tos-cn-ve-"
# 备用目录接口的主机并不固定，这里只保留官方域名范围，不约束 aid、路径或 CDN 桶。
CATALOG_API_HOSTS = ("snssdk.com", "douyin.com", "iesdouyin.com", "amemv.com",
                     "bytedance.com", "bytedanceapi.com", "volcengineapi.com")
FPLAY_FID_SPACE_SIZE = 65536
FPLAY_FID_PAGE_SIZE = 2048  # 旧版缓存页号及历史命中次数使用这个范围。
FPLAY_FID_CHUNK_SIZE = 32  # 原画目录会拒绝过大的 force_fids 列表。
DEFAULT_CATALOG_WORKERS = 24
MAX_CATALOG_WORKERS = 32
DEFAULT_PARSE_ATTEMPTS = 3
MAX_PARSE_ATTEMPTS = 5
DEFAULT_CACHE_DIR = cache_root()
FID_PAGE_CACHE_VERSION = 1
FID_PAGE_TTL = 7 * 24 * 3600
FID_PAGE_LIMIT = 5000
_FID_CACHE_LOCK = RLock()
NEGATIVE_CACHE_TTL = 3600
NEGATIVE_CACHE_VERSION = 3
ACCEPTED_SOURCE_QUALITIES = frozenset(("original", "source"))
# 原片档位的 fid 通常位于低地址区；优先扫描这些区域能显著缩短首命中耗时。
DEFAULT_PAGE_ORDER = (0, 1, 2, 3, 4, 5, 16, 25)
RETRYABLE_PARSE_CODES = frozenset(("source_unavailable", "network_error",
                                   "upstream_empty_response", "upstream_non_json",
                                   "upstream_forbidden"))


class ParseError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _NoOriginalRows(ParseError):
    """目录成功返回了档位，但没有声明原画。"""


class _CatalogScanEmpty(ParseError):
    """同一请求上下文的全部目录页都返回了有效的无原画结果。"""


class _CatalogScanIncomplete(ParseError):
    """本次目录查询有已确认的页面，也有需要补查的页面。"""


class _FidCatalogPages(Sequence[str]):
    """按需拼出既有目录页的地址。"""

    def __init__(self, parts: SplitResult, params: dict[str, list[str]]):
        self.parts = parts
        self.params = params
        self.now_ms = time.time_ns() // 1000000
        self.now_seconds = str(self.now_ms // 1000)

    def __len__(self) -> int:
        return FPLAY_FID_SPACE_SIZE // FPLAY_FID_CHUNK_SIZE

    def __getitem__(self, page):
        if isinstance(page, slice):
            return [self[index] for index in range(len(self))[page]]
        page = range(len(self))[page]
        start = page * FPLAY_FID_CHUNK_SIZE
        chunk = ";".join(f"{value:04x}" for value in range(start, start + FPLAY_FID_CHUNK_SIZE))
        params = self.params.copy()
        params["force_fids"] = [base64.b64encode(chunk.encode("ascii")).decode("ascii")]
        params["_rticket"] = [str(self.now_ms + page)]
        params["ts"] = [self.now_seconds]
        return urlunsplit((self.parts.scheme, self.parts.netloc, self.parts.path,
                           urlencode(params, doseq=True), ""))


class UpstreamRequestRejected(ParseError):
    """Report an HTTP restriction without exposing request or response data."""

    def __init__(self, stage: str, status: int):
        if status == 429:
            super().__init__("upstream_rate_limited", f"{stage}返回 HTTP 429，请稍后重试")
        else:
            super().__init__("upstream_forbidden", f"{stage}拒绝了请求（HTTP {status}）")


def require_original_link(result: dict, *, with_probe: bool = False) -> dict:
    """确认链接来自平台标记的 original/source 档；文件操作还要求媒体证据。"""
    data = result.get("data") if isinstance(result, dict) else None
    if isinstance(data, dict):
        rows = data.get("video_list")
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        probe = data.get("probe")
        if isinstance(row, dict):
            evidence = data.get("source_evidence")
            quality = data.get("official_quality")
            split_keys = ("dash_mux_required", "dash_mux", "dash", "audio_url", "audio_urls",
                          "audio_size", "audio_size_bytes", "source_candidate", "fallback_used")
            download = data.get("download")
            if (evidence == "official_quality"
                    and type(result.get("code")) is int and result["code"] == 0
                    and data.get("source_selected") is True
                    and data.get("fallback_used") is False and data.get("quality") == row.get("quality") == "source"
                    and quality == row.get("official_quality") in ACCEPTED_SOURCE_QUALITIES
                    and evidence == row.get("source_evidence")
                    and isinstance(data.get("url"), str) and data["url"] and data["url"] == row.get("url")
                    and not _is_transcode_media_url(data["url"])
                    and (not with_probe or (isinstance(probe, dict)
                                           and all(probe.get(key) is True for key in ("ok", "has_video", "has_audio"))))
                    and not any(obj.get(key) for obj in (row, data, probe, download) if isinstance(obj, dict)
                                for key in split_keys)):
                return data
    message = ("未取得经过音视频校验的单文件原画" if with_probe
               else "未取得平台明确标记的 original/source 链接")
    raise ParseError("source_unavailable", message)


def require_single_original(result: dict) -> dict:
    return require_original_link(result, with_probe=True)


def _verified_video_track(media: dict) -> dict:
    """登记、探测和下载采用相同的容器证据要求。"""
    if not media.get("has_audio") or not media.get("has_video"):
        raise ParseError("incomplete_media", "该文件不是同时包含音视频轨道的完整 MP4")
    if not media.get("duration_seconds") or media["duration_seconds"] <= 0:
        raise ParseError("incomplete_media", "无法从 MP4 确认有效时长")
    track = next((t for t in media["tracks"] if t.get("type") == "vide"), {})
    if min(track.get("width", 0), track.get("height", 0)) <= 0:
        raise ParseError("incomplete_media", "无法从 MP4 视频轨确认有效分辨率")
    return track


def _declared_positive_int(value) -> int:
    """内部用 0 表示目录未提供数值，目录实际声明的零值仍然无效。"""
    if value is None:
        return 0
    number = int(value)
    if number <= 0 or isinstance(value, bool) or (isinstance(value, float) and value != number):
        raise ValueError("invalid positive integer")
    return number


def _optional_catalog_int(value) -> int:
    try:
        return _declared_positive_int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _check_dimensions(candidate: dict, track: dict) -> None:
    for axis in ("width", "height"):
        declared = candidate.get(axis)
        if declared not in (None, 0) and declared != track[axis]:
            raise ParseError("identity_mismatch", "实际 MP4 分辨率与视频元数据不一致")


def _exception_chain(error: BaseException):
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_tls_error(error: BaseException) -> bool:
    """Recognize requests, OpenSSL, and wrapped adapter TLS exceptions."""
    for current in _exception_chain(error):
        if isinstance(current, (requests.exceptions.SSLError, ssl.SSLError)):
            return True
        # urllib3's SSLError can reach custom adapters without being converted
        # to requests.exceptions.SSLError. Avoid importing urllib3 just for a
        # type check; restrict the fallback to its SSL-named exception class.
        if (type(current).__name__ == "SSLError"
                and type(current).__module__.split(".", 1)[0] in {"urllib3", "ssl"}):
            return True
    return False


def _tls_failure_reason(error: BaseException) -> str:
    """Return a short, non-sensitive reason for an HTTPS failure.

    ``requests`` often wraps an urllib3/OpenSSL error in a message containing
    the complete request path.  Do not expose that text to callers or logs:
    signed query strings and cookies must never become part of a diagnostic.
    The small set of labels below is enough to distinguish deployment
    certificate/proxy problems from a peer abort without depending on a
    particular OpenSSL version or urllib3 exception layout.
    """
    parts: list[str] = []
    for current in _exception_chain(error):
        parts.append(str(current).lower())
    text = " ".join(parts)
    if "certificate verify failed" in text or "unable to get local issuer" in text \
            or "self signed certificate" in text:
        return "证书校验失败"
    if "hostname mismatch" in text or "doesn't match" in text:
        return "证书主机名不匹配"
    if "wrong version number" in text or "unknown protocol" in text \
            or "wrong tls" in text or "protocol version" in text:
        return "TLS 协议与代理或对端不匹配"
    if "tlsv1 alert" in text or "sslv3 alert" in text or "alert" in text:
        return "对端中止了 TLS 握手"
    if "eof occurred" in text or "unexpected eof" in text or "connection reset" in text \
            or "connection closed" in text:
        return "TLS 连接被对端中止"
    return "TLS 握手失败"


def _request_parse_error(error: BaseException,
                         *, stage: str) -> ParseError:
    """Convert a transport exception without leaking URL or credential data."""
    if _is_tls_error(error):
        reason = _tls_failure_reason(error)
        logger.warning("upstream_tls_error stage=%s reason=%s", stage, reason)
        return ParseError(
            "network_tls_error",
            f"{stage} HTTPS 请求失败（{reason}）；请检查解析节点的 CA 证书、"
            "系统时间和 HTTPS 代理配置",
        )
    return ParseError("network_error", f"{stage}请求失败：{type(error).__name__}")


def check_url(url: str, suffixes: tuple[str, ...] | None = None) -> str:
    """媒体地址只校验基本格式，作品入口和特定平台接口仍显式限定域名。"""
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        valid = (p.scheme in ("http", "https") and bool(host) and not p.username and not p.password
                 and p.port in (None, 80, 443)
                 and (suffixes is None
                      or any(host == s or host.endswith("." + s) for s in suffixes)))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        message = ("地址不属于支持的平台域名" if suffixes is not None
                   else "视频地址必须是有效的HTTP或HTTPS地址")
        raise ParseError("invalid_url", message)
    return url


def _media_bucket(url: str) -> str | None:
    """Return the TOS bucket in /tos/cn/<bucket>/<key> when present."""
    try:
        parts = [part for part in urlsplit(url).path.split("/") if part]
    except (TypeError, ValueError):
        return None
    try:
        index = parts.index("tos")
    except ValueError:
        return None
    if index + 3 >= len(parts) or parts[index + 1] != "cn":
        return None
    return parts[index + 2]


def _is_transcode_media_url(url: str) -> bool:
    bucket = _media_bucket(url)
    return bool(bucket and bucket.startswith(TRANSCODE_BUCKET_PREFIX))


def compact_media_url(url: str) -> str:
    """缩短路径签名的抖音 TOS 直链，保留原地址中的类型参数。"""
    parts = urlsplit(url)
    if (parts.scheme != "https"
            or not (parts.hostname or "").endswith(".douyinvod.com")
            or not _SIGNED_DOUYIN_TOS_PATH.fullmatch(parts.path)
            or not parts.query):
        return url
    media_params = []
    for param in parts.query.split("&"):
        key = param.partition("=")[0]
        if key == "mime_type":
            media_params.append(param)
        elif key not in _DOUYIN_TOS_OPTIONAL_PARAMS:
            # 未识别的参数可能参与签名，保留原地址。
            return url
    return parts._replace(query="&".join(media_params)).geturl()


def id_from_url(url: str) -> str | None:
    p = urlsplit(check_url(url, PLATFORM_HOSTS))
    match = re.search(r"/(?:share/)?(?:video|note)/(\d{15,22})(?:/|$)", p.path)
    if match:
        return match.group(1)
    for key in ("modal_id", "aweme_id", "item_id"):
        value = parse_qs(p.query).get(key, [""])[0]
        if re.fullmatch(r"\d{15,22}", value):
            return value
    return None


def resolve_id_local(text: str) -> tuple[str | None, str]:
    """只提取并校验本地输入；短链接的跳转留给实际解析任务。"""
    text = text.strip()
    if re.fullmatch(r"\d{15,22}", text):
        return text, "https://www.douyin.com/video/" + text
    # 分享文案常在链接后直接接中文句号与提示语，不能把它们并入 URL。
    match = re.search(r'https?://[^\s<>"\]。，！；）】]+', text)
    if not match:
        raise ParseError("invalid_input", "请提供抖音视频链接、分享文案或作品 ID")
    url = match.group(0).rstrip("。，！；）)】,;'")
    return id_from_url(url), url


def load_credentials(path: Path) -> tuple[dict[str, str], str | None]:
    """读取普通 Cookie 文件或 dtk-parse 的 credentials.json。"""
    text = path.read_text(encoding="utf-8-sig").strip()
    if text.startswith(("{", "[")):
        data = json.loads(text)
        if isinstance(data, list):
            if not all(isinstance(c, dict) and isinstance(c.get("name"), str)
                       and isinstance(c.get("value"), str) for c in data):
                raise ValueError("Cookie 数组中的每项都需要字符串 name 和 value")
            return {c["name"]: c["value"] for c in data}, None
        if "cookies" in data:
            if not isinstance(data["cookies"], dict):
                raise ValueError("凭据文件的 cookies 必须是对象")
            user_agent = data.get("user_agent")
            return ({str(k): str(v) for k, v in data["cookies"].items()},
                    str(user_agent) if user_agent else None)
        return {str(k): str(v) for k, v in data.items()}, None
    text = ";".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return ({k.strip(): v.strip() for item in text.split(";") if "=" in item
             for k, v in [item.strip().removeprefix("Cookie:").partition("=")[::2]]}, None)


def load_cookies(path: Path) -> dict[str, str]:
    """兼容旧调用：只返回 Cookie 字典。"""
    return load_credentials(path)[0]


def _content_md5(headers) -> str | None:
    """读取官方 CDN 的 Content-MD5；不把 ETag 或 CRC 当作文件 MD5。"""
    value = headers.get("Content-MD5")
    if not isinstance(value, str):
        return None
    try:
        digest = base64.b64decode(value.strip(), validate=True)
    except (ValueError, TypeError):
        return None
    return digest.hex() if len(digest) == 16 else None


def _media_url_expiry(url: str) -> str | None:
    """读取已支持的显式到期参数；dy_q 和路径片段不作为到期时间。"""
    query = parse_qs(urlsplit(url).query)
    return next((query[key][0] for key in
                 ("x-expires", "expires", "x-tos-expires", "url_expire", "expire")
                 if query.get(key)), None)


def signed_query(params: dict, cookies: dict) -> str | None:
    """使用平台下发的访客标识计算网页请求签名。"""
    uifid = next((cookies.get(k) for k in UIFID_NAMES if cookies.get(k)), None)
    if not uifid:
        return None
    stamp = str(int(time.time()))
    signed_params = dict(params)
    verify_fp = cookies.get("s_v_web_id")
    if verify_fp:
        signed_params.setdefault("verifyFp", verify_fp)
        signed_params.setdefault("fp", verify_fp)
    signed_params.update({"uifid": uifid, "timestamp": stamp})
    query = urlencode(signed_params, safe="*-._").replace("~", "%7E")
    signature = hashlib.md5(
        f"{uifid}_{stamp}_A96D855A08C0A9707F8BEF0D9A527E4E_{query}".encode()
    ).hexdigest()
    return query + "&x-secsdk-web-signature=" + signature


def signed_headers(query: str | None) -> dict[str, str]:
    """从同一条查询串提取签名头，保证时间戳不会在秒边界发生变化。"""
    if not query:
        return {}
    params = parse_qs(query)
    return {"uifid": params["uifid"][0], "x-secsdk-web-signature": params["x-secsdk-web-signature"][0],
            "x-secsdk-web-expire": params["timestamp"][0]}


class OriginalParser:
    def __init__(self, *, timeout: float = 20, cookies: dict | None = None,
                 user_agent: str | None = None, auto_guest: bool = True,
                 refresh_guest_on_rejection: bool = True,
                 catalog_workers: int = DEFAULT_CATALOG_WORKERS,
                 parse_attempts: int = DEFAULT_PARSE_ATTEMPTS,
                 cache_dir: Path | None = None):
        if (isinstance(catalog_workers, bool) or not isinstance(catalog_workers, int)
                or not 1 <= catalog_workers <= MAX_CATALOG_WORKERS):
            raise ValueError(f"catalog_workers 必须在 1 到 {MAX_CATALOG_WORKERS} 之间")
        if (isinstance(parse_attempts, bool) or not isinstance(parse_attempts, int)
                or not 1 <= parse_attempts <= MAX_PARSE_ATTEMPTS):
            raise ValueError(f"parse_attempts 必须在 1 到 {MAX_PARSE_ATTEMPTS} 之间")
        self.catalog_workers = catalog_workers
        self.parse_attempts = parse_attempts
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.timeout = timeout
        self.refresh_guest_on_rejection = refresh_guest_on_rejection
        self.auto_guest = auto_guest and not cookies
        self.cookies = dict(cookies or {})
        self.user_agent = user_agent or DETAIL_UA
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": self.user_agent, "Referer": "https://www.douyin.com/"})
        if self.auto_guest:
            guest = cached_guest()
            if guest:
                self.cookies, self.user_agent = guest
                self.session.headers["User-Agent"] = self.user_agent
        for name, value in self.cookies.items():
            self.session.cookies.set(name, value, domain=".douyin.com", path="/")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def _get(self, url, *, hosts=None, headers=None, stage="平台", session=None):
        from urllib.parse import urljoin
        session = session or self.session
        for _ in range(6):
            check_url(url, hosts)
            try:
                response = session.get(url, headers=headers, stream=True,
                                       allow_redirects=False, timeout=self.timeout)
            except _REQUEST_ERRORS as exc:
                raise _request_parse_error(exc, stage=stage) from exc
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise ParseError("upstream_error", "平台跳转缺少 Location")
                url = urljoin(url, location)
                continue
            return response
        raise ParseError("upstream_error", "平台跳转次数超过上限")

    def _json(self, url, *, headers=None, stage="平台接口", session=None) -> dict:
        request_args = {"headers": headers, "stage": stage}
        if session is not None:
            request_args["session"] = session
        with self._get(url, **request_args) as response:
            if response.status_code == 403:
                try:
                    body = response.raw.read(1024, decode_content=True).decode("utf-8", errors="replace")
                except _REQUEST_ERRORS as exc:
                    raise _request_parse_error(exc, stage=f"{stage}响应读取") from exc
                if "Uifid Not Found" in body:
                    raise ParseError("credentials_required", "抖音详情接口缺少 UIFID 访客标识（HTTP 403）")
                if "Signature" in body and "ArgusSecurityPlugin" in body:
                    raise ParseError("credentials_rejected", "抖音拒绝了当前访客签名（HTTP 403），请更新访客凭据")
                raise UpstreamRequestRejected(stage, response.status_code)
            if response.status_code in (429, 444):
                raise UpstreamRequestRejected(stage, response.status_code)
            if response.status_code != 200:
                raise ParseError("upstream_error", f"{stage}返回 HTTP {response.status_code}")
            chunks, size = [], 0
            try:
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > MAX_JSON_BYTES:
                        raise ParseError("upstream_error", "平台 JSON 响应过大")
                    chunks.append(chunk)
            except _REQUEST_ERRORS as exc:
                # stream=True 时，HTTP 200 之后仍可能读取超时或连接中断。
                # 丢弃不完整正文；不把网络故障当作访客失效或原画缺失。
                raise _request_parse_error(exc, stage=f"{stage}响应读取") from exc
            raw = b"".join(chunks)
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                text = raw.decode("utf-8", errors="replace")
                # 仅输出类型和大小，不记录正文、Cookie 或带签名的请求地址。
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", content_type):
                    content_type = "unknown"
                diagnostic = f"HTTP 200，Content-Type={content_type}，响应 {len(raw)} 字节"
                logger.warning("upstream_invalid_json stage=%s status=200 content_type=%s bytes=%d",
                               stage, content_type, len(raw))
                if "wafchallenge" in text or "Please wait" in text or "Uifid" in text:
                    raise ParseError("credentials_required", "抖音返回了访客验证页面，需要先初始化 UIFID 访客标识") from exc
                if not raw.strip():
                    raise ParseError("upstream_empty_response", f"{stage}返回空内容（{diagnostic}）") from exc
                raise ParseError("upstream_non_json", f"{stage}返回非 JSON 内容（{diagnostic}）") from exc
            if not isinstance(data, dict):
                raise ParseError("upstream_error", "平台返回了不支持的 JSON 结构")
            return data

    def resolve_id(self, text: str) -> str:
        content_id, url = resolve_id_local(text)
        if content_id:
            return content_id
        with self._get(url, hosts=PLATFORM_HOSTS, headers={"User-Agent": self.user_agent}) as response:
            content_id = id_from_url(response.url)
            if content_id:
                return content_id
        raise ParseError("invalid_input", "链接中没有找到作品 ID")

    def detail(self, aweme_id: str) -> dict:
        if self.auto_guest and not self.cookies:
            self._use_guest(get_guest())
        try:
            return self._detail_once(aweme_id)
        except ParseError as exc:
            first_error = exc
            if exc.code in DETAIL_FALLBACK_CODES:
                try:
                    return self._detail_gateway_once(aweme_id)
                except ParseError:
                    pass
            if (not self.auto_guest or not self.refresh_guest_on_rejection
                    or first_error.code not in GUEST_RETRY_CODES):
                raise first_error
            logger.warning("guest_refresh_requested aweme_id=%s reason=%s",
                           aweme_id, first_error.code)
        self._use_guest(get_guest(rejected=self.cookies))
        # 仅自动更新一次；再次失败时返回真实原因，不无休止重试。
        try:
            return self._detail_once(aweme_id)
        except ParseError as exc:
            if exc.code in DETAIL_FALLBACK_CODES:
                return self._detail_gateway_once(aweme_id)
            raise

    def _use_guest(self, guest: tuple[dict[str, str], str]):
        cookies, user_agent = guest
        self.cookies, self.user_agent = cookies, user_agent
        self.session.cookies.clear()
        self.session.headers["User-Agent"] = user_agent
        for name, value in cookies.items():
            self.session.cookies.set(name, value, domain=".douyin.com", path="/")

    def _refresh_guest(self):
        """原画档位按访客会话分组；重试时换一份匿名访客，而不是复用同一会话。"""
        if not self.auto_guest:
            return
        self._use_guest(get_guest(rejected=self.cookies, force=True))

    def _link_cache_visitor(self) -> str | None:
        if self.cache_dir is None or not self.auto_guest or not self.cookies:
            return None
        credentials = json.dumps([self.user_agent, self.cookies], sort_keys=True)
        return hashlib.sha256(credentials.encode("utf-8")).hexdigest()

    def _remember_link(self, result: dict, data: dict) -> None:
        visitor = self._link_cache_visitor()
        if visitor is None:
            return
        now = time.time()
        deadline = now + LINK_CACHE_TTL
        catalog_expiry = expiry_seconds(data.get("expires_at"))
        for url in data["video_list"][0]["urls"]:
            url_expiry = expiry_seconds(_media_url_expiry(url))
            declared = [value for value in (catalog_expiry, url_expiry) if value is not None]
            if not declared:
                return
            deadline = min(deadline, min(declared) - LINK_EXPIRY_MARGIN)
        if deadline > now:
            save_recent_link(self.cache_dir, data["aweme_id"], visitor, result, deadline, now)

    def _fid_page_cache_file(self) -> Path | None:
        return self.cache_dir / "fid_pages.json" if self.cache_dir else None

    def _read_fid_cache(self) -> dict:
        path = self._fid_page_cache_file()
        if path is None:
            return {}
        try:
            with _FID_CACHE_LOCK:
                data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != FID_PAGE_CACHE_VERSION:
            return {}
        return data

    def _read_fid_pages(self) -> dict:
        pages = self._read_fid_cache().get("pages")
        return pages if isinstance(pages, dict) else {}

    def _read_page_frequency(self) -> dict[int, int]:
        frequency = self._read_fid_cache().get("frequency")
        if not isinstance(frequency, dict):
            return {}
        result = {}
        for key, value in frequency.items():
            try:
                page, count = int(key), int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= page < FPLAY_FID_SPACE_SIZE // FPLAY_FID_PAGE_SIZE and count > 0:
                result[page] = count
        return result

    def _write_fid_cache(self, cache: dict, aweme_id: str = ""):
        path = self._fid_page_cache_file()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
            temporary.write_text(json.dumps({"version": FID_PAGE_CACHE_VERSION, **cache},
                                            ensure_ascii=False, separators=(",", ":")),
                                 encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            logger.warning("fid_page_cache_write_failed aweme_id=%s", aweme_id)

    def _load_negative(self, aweme_id: str, quality: str = "original") -> bool:
        negative = self._read_fid_cache().get("negative")
        if not isinstance(negative, dict):
            return False
        entry = negative.get(aweme_id)
        if (not isinstance(entry, dict) or entry.get("version") != NEGATIVE_CACHE_VERSION
                or entry.get("quality") != quality):
            return False
        checked = entry.get("checked_at")
        return (isinstance(checked, (int, float)) and not isinstance(checked, bool)
                and 0 <= time.time() - checked <= NEGATIVE_CACHE_TTL)

    def _save_negative(self, aweme_id: str, quality: str = "original"):
        if self.cache_dir is None:
            return
        now = int(time.time())
        cache = self._read_fid_cache()
        negative = {}
        for key, entry in (cache.get("negative") or {}).items():
            if not isinstance(entry, dict) or entry.get("version") != NEGATIVE_CACHE_VERSION:
                continue
            checked = entry.get("checked_at")
            if (isinstance(checked, (int, float)) and not isinstance(checked, bool)
                    and 0 <= now - checked <= NEGATIVE_CACHE_TTL):
                negative[key] = entry
        negative[aweme_id] = {"version": NEGATIVE_CACHE_VERSION, "quality": quality,
                              "checked_at": now}
        self._write_fid_cache({"pages": self._read_fid_pages(),
                               "frequency": {str(key): value
                                             for key, value in self._read_page_frequency().items()},
                               "negative": negative}, aweme_id)

    def _page_order(self) -> list[int]:
        """命中页先验排序；实际命中次数会逐步覆盖默认先验。"""
        page_count = FPLAY_FID_SPACE_SIZE // FPLAY_FID_PAGE_SIZE
        frequency = self._read_page_frequency()
        order = sorted(frequency, key=lambda page: (-frequency[page], page))
        for page in DEFAULT_PAGE_ORDER:
            if page < page_count and page not in order:
                order.append(page)
        order.extend(page for page in range(page_count) if page not in order)
        chunks_per_page = FPLAY_FID_PAGE_SIZE // FPLAY_FID_CHUNK_SIZE
        return [page * chunks_per_page + offset for page in order for offset in range(chunks_per_page)]

    def _load_fid(self, aweme_id: str, *, pages: dict | None = None) -> str | None:
        entry = (self._read_fid_pages() if pages is None else pages).get(aweme_id)
        if not isinstance(entry, dict):
            return None
        fid = entry.get("fid")
        checked = entry.get("checked_at")
        if (not isinstance(fid, str) or re.fullmatch(r"[0-9a-fA-F]{4}", fid) is None
                or not isinstance(checked, (int, float))
                or time.time() - checked > FID_PAGE_TTL):
            return None
        return fid.lower()

    def _save_fid(self, aweme_id: str, fid: str):
        path = self._fid_page_cache_file()
        if path is None or re.fullmatch(r"[0-9a-fA-F]{4}", fid) is None:
            return
        now = int(time.time())
        cache = self._read_fid_cache()
        pages = self._read_fid_pages()
        entry = dict(pages.get(aweme_id) or {})
        entry.update({"fid": fid.lower(), "checked_at": now})
        pages[aweme_id] = entry
        negative = {key: value for key, value in (cache.get("negative") or {}).items()
                    if key != aweme_id}
        self._write_fid_cache({"pages": pages,
                               "frequency": {str(key): value
                                             for key, value in self._read_page_frequency().items()},
                               "negative": negative}, aweme_id)

    def _fid_catalog_url(self, model: dict, fid: str) -> str:
        parts = urlsplit(self._issued_catalog_url(model))
        params = parse_qs(parts.query, keep_blank_values=True)
        params["force_fids"] = [base64.b64encode(fid.encode("ascii")).decode("ascii")]
        params["_rticket"] = [str(time.time_ns() // 1000000)]
        params["ts"] = [str(int(time.time()))]
        return urlunsplit((parts.scheme, parts.netloc, parts.path,
                           urlencode(params, doseq=True), ""))

    def _load_fid_hint_pages(self, aweme_id: str, *, pages: dict | None = None) -> range:
        """把缓存页映射到现在的请求批次，兼容旧版 2048 项的页号。"""
        entry = (self._read_fid_pages() if pages is None else pages).get(aweme_id)
        if not isinstance(entry, dict):
            return range(0)
        page = entry.get("page")
        chunk = entry.get("chunk")
        checked = entry.get("checked_at")
        if (type(chunk) is not int or chunk not in (FPLAY_FID_CHUNK_SIZE, FPLAY_FID_PAGE_SIZE)
                or entry.get("space") != FPLAY_FID_SPACE_SIZE):
            return range(0)
        page_count = FPLAY_FID_SPACE_SIZE // chunk
        if (isinstance(page, bool) or not isinstance(page, int)
                or not 0 <= page < page_count):
            return range(0)
        if not isinstance(checked, (int, float)) or time.time() - checked > FID_PAGE_TTL:
            return range(0)
        start = page * chunk // FPLAY_FID_CHUNK_SIZE
        stop = (page + 1) * chunk // FPLAY_FID_CHUNK_SIZE
        return range(start, stop)

    def fid_hint_work_ids(self) -> set[str]:
        """返回有有效目录提示的作品 ID，供批量取址安排任务顺序。"""
        pages = self._read_fid_pages()
        return {work_id for work_id in pages if self._load_fid(work_id, pages=pages)
                or self._load_fid_hint_pages(work_id, pages=pages)}

    def _save_fid_page(self, aweme_id: str, page: int):
        path = self._fid_page_cache_file()
        page_count = FPLAY_FID_SPACE_SIZE // FPLAY_FID_CHUNK_SIZE
        if path is None or not 0 <= page < page_count:
            return
        now = int(time.time())
        cache = self._read_fid_cache()
        pages = {}
        for key, entry in self._read_fid_pages().items():
            if not isinstance(entry, dict):
                continue
            checked = entry.get("checked_at")
            if isinstance(checked, (int, float)) and now - checked <= FID_PAGE_TTL:
                pages[str(key)] = entry
        entry = {"page": page, "chunk": FPLAY_FID_CHUNK_SIZE,
                 "space": FPLAY_FID_SPACE_SIZE, "checked_at": now}
        previous_fid = (pages.get(aweme_id) or {}).get("fid")
        if isinstance(previous_fid, str):
            entry["fid"] = previous_fid
        pages[aweme_id] = entry
        if len(pages) > FID_PAGE_LIMIT:
            newest = sorted(pages.items(),
                            key=lambda item: item[1].get("checked_at", 0),
                            reverse=True)[:FID_PAGE_LIMIT]
            pages = dict(newest)
        frequency = self._read_page_frequency()
        previous_page = page * FPLAY_FID_CHUNK_SIZE // FPLAY_FID_PAGE_SIZE
        frequency[previous_page] = min(frequency.get(previous_page, 0) + 1, 100000)
        negative = {key: value for key, value in (cache.get("negative") or {}).items()
                    if key != aweme_id}
        self._write_fid_cache({"pages": pages,
                               "frequency": {str(key): value
                                             for key, value in frequency.items()},
                               "negative": negative}, aweme_id)

    def _detail_once(self, aweme_id: str) -> dict:
        params = {"aweme_id": aweme_id, "aid": "392139", "device_platform": "webapp"}
        signed = signed_query(params, self.cookies)
        url = DETAIL_URL + "?" + (signed or urlencode(params))
        data = self._json(url, headers={"User-Agent": self.user_agent, **signed_headers(signed)},
                          stage="作品详情接口")
        detail = data.get("aweme_detail")
        if not isinstance(detail, dict) or str(detail.get("aweme_id")) != aweme_id:
            raise ParseError("detail_unavailable", "平台未返回该作品详情，作品可能不可见")
        return detail

    def _detail_gateway_once(self, aweme_id: str) -> dict:
        """网页详情被过滤时，用官方网关详情拿同一作品的 video_model/fallback。"""
        params = {"aweme_id": aweme_id, "aid": "392139", "device_platform": "web"}
        url = DETAIL_GATEWAY_URL + "?" + urlencode(params)
        data = self._json(url, headers={
            "User-Agent": DETAIL_GATEWAY_UA,
            "Accept": "application/json, text/plain, */*",
        }, stage="网关作品详情接口")
        detail = data.get("aweme_detail")
        if not isinstance(detail, dict) or str(detail.get("aweme_id")) != aweme_id:
            raise ParseError("detail_unavailable", "网关详情未返回该作品，作品可能不可见")
        return detail

    @staticmethod
    def _video_rows(model: dict) -> list[dict]:
        """兼容详情 video_meta 包装和 fplay 平铺档位，保留外层地址与加密标记。"""
        rows = model.get("video_list")
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            return []
        normalized = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            meta = row.get("video_meta")
            if not isinstance(meta, dict):
                normalized.append(dict(row))
                continue
            item = {**row, **meta}
            # 两处声明不一致时不把较宽松的声明当成原画证据。
            if (row.get("quality") and meta.get("quality") and
                    str(row["quality"]).lower() != str(meta["quality"]).lower()):
                item["quality"] = "conflicting"
            for key in ("encrypt", "spade_a", "encryption_method"):
                item[key] = row.get(key) or meta.get(key)
            normalized.append(item)
        return normalized

    def source_streams(self, detail: dict) -> tuple[dict, list[dict]]:
        """返回首组明确原画候选；parse 会继续尝试后续组直到媒体校验通过。"""
        groups = self._source_stream_groups(detail)
        try:
            return next(groups)
        finally:
            groups.close()

    def _read_catalog(self, url: str, selector: str, *, session=None) -> dict:
        stage = {"issued": "网页原样播放目录", "cached_page": "缓存原画目录页"}.get(selector, "原画接口")
        return self._json(url, stage=stage, session=session)

    def _copy_session(self) -> requests.Session:
        """并发目录请求各用自己的 Session；requests.Session 不保证跨线程安全。"""
        session = requests.Session()
        session.headers.update(dict(self.session.headers))
        session.cookies.update(self.session.cookies)
        session.verify = self.session.verify
        session.proxies = dict(self.session.proxies)
        session.cert = self.session.cert
        session.trust_env = self.session.trust_env
        return session

    def _read_catalogs(self, urls: Sequence[str], pages: list[int], *, ordered: bool
                       ) -> Generator[tuple[int, dict | None, ParseError | None], None, None]:
        """复用整轮的线程和连接，取链接时有空闲位置就继续查下一页。"""
        workers = min(self.catalog_workers, len(pages))
        if not workers:
            return
        sessions = [self._copy_session() for _ in range(workers)]
        available = queue.SimpleQueue()
        for session in sessions:
            available.put(session)

        def fetch(page):
            session = available.get()
            try:
                return page, self._read_catalog(urls[page], "original", session=session), None
            except ParseError as exc:
                return page, None, exc
            finally:
                available.put(session)

        try:
            if workers == 1:
                for page in pages:
                    yield fetch(page)
                return
            executor = ThreadPoolExecutor(max_workers=workers)
            try:
                if ordered:
                    for start in range(0, len(pages), workers):
                        batch = list(executor.map(fetch, pages[start:start + workers]))
                        yield from batch
                    return
                remaining = iter(pages)
                pending = {executor.submit(fetch, page) for page in islice(remaining, workers)}
                while pending:
                    ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                    results = [future.result() for future in ready]
                    # 已收到明确限制时，先交给调用方停止这一轮。
                    results.sort(key=lambda result: (not isinstance(result[2], UpstreamRequestRejected),
                                                     result[2] is not None))
                    yield from results
                    pending.update(executor.submit(fetch, page) for page in islice(remaining, len(ready)))
            finally:
                executor.shutdown(wait=True, cancel_futures=True)
        finally:
            for session in sessions:
                session.close()

    def _catalog_request_key(self, url: str) -> tuple:
        request = self.session.prepare_request(requests.Request("GET", url))
        parts = urlsplit(request.url)
        params = parse_qs(parts.query, keep_blank_values=True)
        params.pop("_rticket", None)
        params.pop("ts", None)
        resource = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params, doseq=True), ""))
        return resource, tuple(sorted(request.headers.items()))

    def _source_stream_groups(self, detail: dict, *, with_probe: bool = True,
                              quick: bool = False, scan_uncached_pages: bool = True,
                              catalog_misses: dict[tuple, set[int]] | None = None,
                              prefer_quality: str = "original",
                              scan_timeout_seconds: float | None = None):
        """按需尝试详情内嵌模型、官方两种选档和原片分发，不预先请求所有路线。"""
        video = detail.get("video") or {}
        video_id = (video.get("play_addr") or {}).get("uri")
        if not video_id:
            code = "source_unavailable" if scan_uncached_pages else "catalog_miss"
            raise ParseError(code, "详情未下发视频标识")
        aweme_key = str(detail.get("aweme_id") or "")
        source_only = prefer_quality == "source"
        model = video.get("video_model")
        last_error = None
        issued_candidates = []

        def collect_group(payload):
            return self._source_candidates(payload, video_id, with_probe=with_probe,
                                           redispatch_candidates=issued_candidates,
                                           required_quality="source" if source_only else None)

        try:
            model = json.loads(model) if isinstance(model, str) else model
        except ValueError:
            model = None
            last_error = ParseError("source_unavailable", "video_model 不是有效 JSON")
        if not isinstance(model, dict):
            model = {}
            last_error = last_error or ParseError("source_unavailable", "平台未下发 video_model")
        elif model.get("video_id") != video_id:
            raise ParseError("identity_mismatch", "详情与播放模型的视频标识不一致")
        # 网页详情已下发的完整模型也有独立原画/地址；不能只把它当作 fallback 容器。
        if model.get("video_list"):
            embedded = {"code": 0, "video_info": {"code": 0, "data": model}}
            try:
                group = collect_group(embedded)
            except ParseError as exc:
                if exc.code != "source_unavailable":
                    raise
                last_error = exc
            else:
                yield group
        cached_pages = self._read_fid_pages()
        cached_fid = self._load_fid(aweme_key, pages=cached_pages)
        if cached_fid:
            # 已知精确 fid 时只请求这一个 fid；它比整页命中更稳定。
            try:
                fid_url = self._fid_catalog_url(model, cached_fid)
            except ParseError as exc:
                if exc.code != "source_unavailable":
                    raise
                last_error = exc
            else:
                try:
                    payload = self._read_catalog(fid_url, "original")
                except ParseError as exc:
                    if exc.code != "source_unavailable":
                        raise
                    last_error = exc
                else:
                    try:
                        group = collect_group(payload)
                    except ParseError as exc:
                        if exc.code != "source_unavailable":
                            raise
                        last_error = exc
                    else:
                        logger.info("original_fid_hit aweme_id=%s fid=%s",
                                    aweme_key, cached_fid)
                        yield group
        # 兼容旧缓存页，命中原画后只记录实际命中的批次。
        hint_pages = list(self._load_fid_hint_pages(aweme_key, pages=cached_pages))
        if source_only:
            # source 模式只接受目录明确标记的 source 档；整片 fid 枚举耗时且
            # 只可能返回 original，不能用来满足严格的 source 请求。
            hint_pages = []
        if not scan_uncached_pages and len(hint_pages) > 1:
            hint_pages = []
        enum_urls = None
        if hint_pages:
            enum_urls = self._internal_fid_catalog_urls(model)
            hint_pages = [page for page in hint_pages if page < len(enum_urls)]
        if hint_pages:
            found = False
            for refresh in ((False, True) if scan_uncached_pages else (False,)):
                if refresh:
                    if found or not self.auto_guest:
                        break
                    logger.info("original_catalog_hint_miss aweme_id=%s pages=%d", aweme_key, len(hint_pages))
                    try:
                        self._refresh_guest()
                    except ParseError as exc:
                        logger.warning("guest_refresh_failed aweme_id=%s reason=%s", aweme_key, exc.code)
                        break
                for page in hint_pages:
                    try:
                        group = collect_group(self._read_catalog(enum_urls[page], "cached_page"))
                    except ParseError as exc:
                        if exc.code != "source_unavailable":
                            raise
                        last_error = exc
                        continue
                    found = True
                    logger.info("original_catalog_hint aweme_id=%s page=%d", aweme_key, page)
                    for candidate in group[1]:
                        candidate["_catalog_page"] = page
                    yield group
        try:
            request_urls = self._fallback_source_urls(model)
        except ParseError as exc:
            if exc.code != "source_unavailable":
                raise
            request_urls = []
            last_error = exc
        for stage, request_url in zip(("original", "source", "source-vid"), request_urls):
            payload = self._read_catalog(request_url, stage)
            try:
                group = collect_group(payload)
            except ParseError as exc:
                if exc.code != "source_unavailable":
                    raise
                last_error = exc
            else:
                yield group
        issued_error = None
        if request_urls:
            issued_url = self._issued_catalog_url(model)
            if issued_url not in request_urls:
                try:
                    group = collect_group(self._read_catalog(issued_url, "issued"))
                except ParseError as exc:
                    if exc.code == "source_unavailable":
                        last_error = exc
                    elif exc.code == "upstream_error":
                        # 原样目录的普通 HTTP 错误仍允许尝试原来的后续选档。
                        issued_error = exc
                    else:
                        raise
                else:
                    yield group

        # 已从本次回包取得原画身份时，先尝试重新分发，省去目录枚举。
        refreshed_identities = set()
        dispatch_error = None

        def redispatch_issued(start=0, *, page=None):
            nonlocal dispatch_error
            for candidate in islice(issued_candidates, start, None):
                identity = (candidate.get("file_id"), candidate.get("file_hash"))
                if identity in refreshed_identities:
                    continue
                refreshed_identities.add(identity)
                try:
                    refreshed = self._redispatch_source_candidate(detail, video_id, candidate)
                except ParseError as exc:
                    if page is None or exc.code not in ("network_error", "network_tls_error", "upstream_error"):
                        raise
                    # 提前取址失败时，后续目录仍可能直接给出地址。
                    dispatch_error = exc
                    continue
                if refreshed is not None:
                    if page is not None:
                        refreshed["_catalog_page"] = page
                    yield ({"status": 10, "video_id": video_id,
                            "video_duration": refreshed["duration_seconds"]}, [refreshed])

        yield from redispatch_issued()
        if source_only:
            if dispatch_error is not None:
                raise dispatch_error
            if issued_error is not None:
                raise issued_error
            raise ParseError("source_unavailable",
                             "该作品没有可用的 quality=source 档位") from last_error
        if not scan_uncached_pages:
            if issued_error is not None:
                raise issued_error
            raise ParseError("catalog_miss", "常规目录和已有命中缓存未返回原画地址") from last_error
        # 部分作品只下发转码用的 16 位内部 fid；原片 fid 不在默认清单里。
        # 仅对平台明确签发内部 fid 列表的 fallback 启用有界枚举，避免改变普通接口语义。
        # 整轮复用线程和连接。需要媒体验证时仍按页序处理候选。
        if enum_urls is None:
            enum_urls = self._internal_fid_catalog_urls(model)
        page_count = len(enum_urls)
        if page_count == FPLAY_FID_SPACE_SIZE // FPLAY_FID_CHUNK_SIZE:
            page_order = self._page_order()
        else:
            page_order = list(range(page_count))
        if hint_pages:
            checked_pages = set(hint_pages)
            page_order = [page for page in page_order if page not in checked_pages]
        confirmed_misses = None
        if catalog_misses is not None and enum_urls and not hint_pages:
            # 只在同一作品和实际请求上下文中复用已确认的页面。
            scan_key = (video_id, page_count, self._catalog_request_key(enum_urls[0]))
            confirmed_misses = catalog_misses.setdefault(scan_key, set())
            if confirmed_misses:
                page_order = [page for page in page_order if page not in confirmed_misses]
                logger.info("original_catalog_resume aweme_id=%s confirmed=%d remaining=%d",
                            aweme_key, len(confirmed_misses), len(page_order))
        if quick:
            page_order = page_order[:self.catalog_workers]
            logger.info("original_catalog_quick aweme_id=%s pages=%d",
                        detail.get("aweme_id"), len(page_order))
        scan_deadline = (time.monotonic() + scan_timeout_seconds
                         if scan_timeout_seconds is not None else None)
        logger.info("original_catalog_scan_start aweme_id=%s pages=%d timeout=%s",
                    aweme_key, len(page_order), scan_timeout_seconds or 0)
        with closing(self._read_catalogs(enum_urls, page_order, ordered=with_probe)) as results:
            for page, payload, error in results:
                if scan_deadline is not None and time.monotonic() >= scan_deadline:
                    logger.warning("original_catalog_timeout aweme_id=%s pages=%d",
                                   aweme_key, len(page_order))
                    raise ParseError("catalog_timeout", "后台 fid 扫描超过时间上限")
                if error is not None:
                    if error.code == "network_error" and confirmed_misses and not with_probe:
                        raise _CatalogScanIncomplete(error.code, str(error)) from error
                    if error.code != "source_unavailable":
                        raise error
                    last_error = error
                    continue
                previous_count = len(issued_candidates)
                try:
                    group = collect_group(payload)
                except ParseError as exc:
                    if exc.code != "source_unavailable":
                        raise
                    last_error = exc
                    if confirmed_misses is not None and isinstance(exc, _NoOriginalRows):
                        confirmed_misses.add(page)
                    if not with_probe and len(issued_candidates) > previous_count:
                        yield from redispatch_issued(previous_count, page=page)
                else:
                    logger.info("original_catalog_hit aweme_id=%s page=%d", aweme_key, page)
                    for candidate in group[1]:
                        candidate["_catalog_page"] = page
                    yield group
        yield from redispatch_issued()
        if dispatch_error is not None:
            raise dispatch_error
        if issued_error is not None:
            raise issued_error
        if last_error is None:
            last_error = ParseError("source_unavailable", "官方接口未返回可用原画")
        # 此字段是响应中的上下文标记，不能单独解释为何当前未取得原片。
        hdr_note = ("（详情标记 is_source_HDR=1；该标记不能单独确定原片取址失败的原因）"
                    if str(video.get("is_source_HDR")) in ("1", "True") else "")
        error_type = ParseError
        if confirmed_misses:
            if len(confirmed_misses) == page_count and not issued_candidates:
                error_type = _CatalogScanEmpty
            elif len(confirmed_misses) < page_count and not quick and not with_probe:
                error_type = _CatalogScanIncomplete
        raise error_type("source_unavailable", f"获取原画失败：{last_error}{hdr_note}") from last_error

    @staticmethod
    def _issued_catalog_url(model: dict) -> str:
        fallback = model.get("fallback_api")
        url = fallback.get("fallback_api") if isinstance(fallback, dict) else fallback
        if not isinstance(url, str):
            raise ParseError("source_unavailable", "平台未下发备用播放接口")
        # aid、主机路径和 CDN 桶都不固定；按平台下发的地址原样请求，
        # 响应身份仍由 video_id 和后续媒体校验确认。
        check_url(url, CATALOG_API_HOSTS)
        return url

    @staticmethod
    def _fallback_source_urls(model: dict) -> list[str]:
        p = urlsplit(OriginalParser._issued_catalog_url(model))
        # 保留官方签发的上下文，仅修改已验证的选择参数。
        original_params = parse_qs(p.query, keep_blank_values=True)
        original_params.pop("logo_type", None)
        original_params["force_fids"] = [base64.b64encode(b"original").decode("ascii")]
        original_params["codec_type"] = ["5"]
        source_params = parse_qs(p.query, keep_blank_values=True)
        source_params.pop("logo_type", None)
        source_params["stream_type"] = ["source"]
        urls = [urlunsplit((p.scheme, p.netloc, p.path, urlencode(params, doseq=True), ""))
                for params in (original_params, source_params)]
        # 部分作品的整文件原画直接以作品源 VID 作为 file_id；source 选择器可一次取回。
        video_id = model.get("video_id")
        if isinstance(video_id, str) and video_id:
            try:
                encoded_vid = base64.b64encode(video_id.encode("ascii")).decode("ascii")
            except UnicodeError:
                return urls
            vid_params = parse_qs(p.query, keep_blank_values=True)
            vid_params.pop("logo_type", None)
            vid_params["stream_type"] = ["source"]
            vid_params["force_fids"] = [encoded_vid]
            urls.append(urlunsplit((p.scheme, p.netloc, p.path,
                                    urlencode(vid_params, doseq=True), "")))
        return urls

    @staticmethod
    def _internal_fid_catalog_urls(model: dict) -> Sequence[str]:
        """按需生成未列入默认清单的目录页地址。"""
        try:
            parts = urlsplit(OriginalParser._issued_catalog_url(model))
        except ParseError:
            return []
        issued = parse_qs(parts.query, keep_blank_values=True)
        encoded_fids = issued.get("force_fids", [])
        for encoded in encoded_fids:
            try:
                decoded = base64.b64decode(encoded, validate=True).decode("ascii")
            except (ValueError, UnicodeError):
                continue
            fids = decoded.split(";")
            if fids and all(re.fullmatch(r"[0-9a-fA-F]{4}", fid) for fid in fids):
                return _FidCatalogPages(parts, issued)
        return []

    def _redispatch_source_candidate(self, detail: dict, video_id: str, candidate: dict) -> dict | None:
        """只使用本次官方 original 回包的文件身份重新取得地址。"""
        file_hash = candidate.get("file_hash")
        if not isinstance(file_hash, str) or re.fullmatch(r"[a-fA-F0-9]{32}", file_hash) is None:
            return None
        if not candidate.get("file_id") or not candidate.get("size"):
            return None
        record = {
            "aweme_id": str(detail.get("aweme_id") or ""), "video_id": video_id,
            "file_id": candidate.get("file_id") or video_id,
            "file_hash": file_hash, "size": candidate.get("size"),
            "width": candidate.get("width"), "height": candidate.get("height"),
            "duration_seconds": candidate.get("duration_seconds"),
        }
        url = self._dispatch_official_original(record)
        if url is None:
            return None
        expires_at = _media_url_expiry(url)
        return {**candidate, "url": url, "urls": [url], "expires_at": expires_at,
                "level": "原画（官方重新分发）"}

    def _dispatch_official_original(self, record: dict) -> str | None:
        """用记录里的整文件 file_hash 打官方原片分发，返回通过大小校验的最终地址。

        返回 None 表示官方不认这个哈希（404、非 MP4 或大小对不上），调用方应继续失败。
        """
        video_id = str(record.get("video_id") or "")
        file_id = str(record.get("file_id") or video_id)
        for line in ("0", "1", "2"):
            params = {
                "video_id": video_id,
                "file_id": file_id,
                "line": line,
                "is_play_url": "1",
                "source": "PackSourceEnum_AWEME_DETAIL",
                "sign": str(record["file_hash"]).lower(),
            }
            dispatch_url = "https://www.douyin.com/aweme/v1/play/?" + urlencode(params)
            try:
                with self._get(dispatch_url, headers={
                        "Range": "bytes=0-15", "Accept-Encoding": "identity"}) as response:
                    if response.status_code in (403, 429, 444):
                        raise UpstreamRequestRejected("官方原片分发接口", response.status_code)
                    if response.status_code == 404:
                        continue
                    if response.status_code not in (200, 206):
                        raise ParseError("upstream_error",
                                         f"官方原片分发接口返回 HTTP {response.status_code}")
                    match = re.fullmatch(r"bytes 0-15/(\d+)",
                                         response.headers.get("Content-Range", ""))
                    try:
                        first = response.raw.read(16, decode_content=False)
                    except _REQUEST_ERRORS as exc:
                        raise _request_parse_error(exc, stage="官方原片分发响应读取") from exc
                    if response.status_code != 206 or not match or first[4:8] != b"ftyp":
                        continue
                    size = int(match.group(1))
                    if size != int(record["size"]):
                        logger.info("original_size_mismatch aweme_id=%s line=%s reason=size_mismatch",
                                    record.get("aweme_id"), line)
                        continue
                    final_url = response.url
                    check_url(final_url)
                    return final_url
            except (requests.RequestException, OSError, ValueError) as exc:
                raise _request_parse_error(exc, stage="官方原片分发接口") from exc
        return None

    @staticmethod
    def _candidate_rank(candidate: dict) -> tuple:
        return (candidate["official_quality"] == "original",
                candidate["width"] * candidate["height"], candidate["bit_rate"], candidate["size"])

    def _source_candidates(self, payload: dict, video_id: str, *,
                           with_probe: bool = True,
                           redispatch_candidates: list[dict] | None = None,
                           required_quality: str | None = None) -> tuple[dict, list[dict]]:
        """筛选官方原画地址，可同时收集供重新分发使用的原画元数据。"""
        info = payload.get("video_info") or {}
        data = info.get("data") or {}
        if payload.get("code") != 0 or info.get("code") != 0 or data.get("status") != 10:
            raise ParseError("source_unavailable", "官方备用接口没有返回可用原画")
        if data.get("video_id") != video_id:
            raise ParseError("identity_mismatch", "原画接口返回了另一个视频")
        rows = data.get("video_list")
        if rows is not None and not isinstance(rows, (dict, list)):
            raise ParseError("source_unavailable", "原画接口返回的视频档位列表格式异常")
        rows = self._video_rows(data)
        if not rows:
            raise ParseError("source_unavailable", "原画接口未返回有效的视频档位")
        candidates = []
        accepted_count = 0
        # 只汇总固定原因与数量，不把上游地址、密钥或任意响应文本放入错误消息。
        rejected = {"视频元数据异常": 0,
                    "非 MP4 格式": 0, "带媒体加密标记": 0, "缺少播放地址": 0,
                    "地址解码失败": 0, "地址校验未通过": 0, "转码桶": 0}
        for row in rows:
            quality = str(row.get("quality") or "").strip().lower()
            if quality not in ACCEPTED_SOURCE_QUALITIES:
                continue
            if required_quality is not None and quality != required_quality:
                continue
            accepted_count += 1
            if row.get("vtype") != "mp4":
                rejected["非 MP4 格式"] += 1
                continue
            if row.get("encrypt") or row.get("spade_a") or row.get("encryption_method"):
                rejected["带媒体加密标记"] += 1
                continue
            urls = []
            has_address = False
            for key in ("main_url", "backup_url_1", "backup_url_2", "backup_url_3", "backup_url"):
                address = row.get(key)
                if not address:
                    continue
                has_address = True
                if not isinstance(address, str) or not address.startswith(("https://", "http://")):
                    try:
                        address = decode_url(address, data.get("key_seed", ""))
                    except (ValueError, TypeError, UnicodeError):
                        rejected["地址解码失败"] += 1
                        continue
                try:
                    url = check_url(address)
                except ParseError:
                    rejected["地址校验未通过"] += 1
                    continue
                if _is_transcode_media_url(url):
                    rejected["转码桶"] += 1
                    continue
                if url not in urls:
                    urls.append(url)
                    if not with_probe:
                        break
            if not has_address:
                rejected["缺少播放地址"] += 1
            direct_link = bool(urls) and not with_probe
            if direct_link:
                # 平台标记决定原画身份，目录中的数值只随链接一起返回。
                width, height, size, bit_rate = (
                    _optional_catalog_int(row.get(key)) for key in ("vwidth", "vheight", "size", "bitrate"))
            else:
                try:
                    width = _declared_positive_int(row.get("vwidth"))
                    height = _declared_positive_int(row.get("vheight"))
                    size, bit_rate = int(row.get("size") or 0), int(row.get("bitrate") or 0)
                    if size <= 0 or bit_rate < 0:
                        raise ValueError("invalid_metadata")
                except (TypeError, ValueError, OverflowError):
                    rejected["视频元数据异常"] += 1
                    continue
            if not urls and (redispatch_candidates is None or not (width and height)):
                continue
            candidate = {
                "url": urls[0] if urls else None, "urls": urls, "quality": "source",
                "level": "原画",
                "official_quality": quality, "size": size,
                "source_evidence": "official_quality",
                "width": width, "height": height,
                "bit_rate": bit_rate, "codec": row.get("codec_type"),
                "fps": row.get("float_fps") or row.get("fps"),
                "file_hash": row.get("file_hash"),
                "file_id": row.get("file_id"),
                "expires_at": row.get("url_expire") or data.get("url_expire"),
                "duration_seconds": data.get("video_duration"),
            }
            candidates.append(candidate)

        candidates.sort(key=self._candidate_rank, reverse=True)
        if redispatch_candidates is not None:
            redispatch_candidates.extend(dict(candidate) for candidate in candidates
                                         if candidate["width"] and candidate["height"])
        playable = [candidate for candidate in candidates if candidate["urls"]]
        if playable:
            return data, playable

        if not accepted_count:
            wanted = (f"quality={required_quality}" if required_quality is not None
                      else "quality=original 或 quality=source")
            message = f"当前目录返回 {len(rows)} 条视频记录，未返回 {wanted} 档位"
            if (all(isinstance(row.get("quality"), str)
                    and row["quality"].strip().lower() not in ("", "unknown", "conflicting") for row in rows)
                    and any(row.get("vtype") and row.get("size") for row in rows)):
                raise _NoOriginalRows("source_unavailable", message)
        else:
            reasons = "、".join(f"{reason} {count} 项" for reason, count in rejected.items() if count)
            wanted = required_quality or "original/source"
            message = f"原画接口返回了 {accepted_count} 个 {wanted} 档位，但没有可用的完整 MP4 地址：{reasons}"
        raise ParseError("source_unavailable", message)

    def _probe_range(self, url: str, start: int, end: int, *, total: int | None = None):
        with self._get(url, headers={"Range": f"bytes={start}-{end}"}) as response:
            if response.status_code in (429, 444):
                stage = "媒体接口" if total is None else "媒体范围读取"
                raise UpstreamRequestRejected(stage, response.status_code)
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
            if response.status_code != 206 or not match:
                raise ParseError("probe_failed", "CDN 不支持有效的范围读取")
            first, last, size = map(int, match.groups())
            if (first != start or last != min(end, size - 1) or last < first
                    or (total is not None and size != total)):
                raise ParseError("probe_failed", "CDN 范围读取响应不一致")
            count = last - first + 1
            try:
                body = response.raw.read(count, decode_content=True)
            except _REQUEST_ERRORS as exc:
                raise _request_parse_error(exc, stage="媒体响应读取") from exc
            if len(body) != count:
                raise ParseError("probe_failed", "CDN 范围读取响应不完整")
            return body, response.url, size

    def probe(self, candidate: dict) -> dict:
        last = None
        all_incomplete = True
        for url in candidate["urls"]:
            try:
                initial_count = min(candidate["size"] or MP4_PROBE_BLOCK_BYTES, MP4_PROBE_BLOCK_BYTES)
                block, final_url, size = self._probe_range(url, 0, initial_count - 1)
                if block[4:8] != b"ftyp":
                    raise ParseError("probe_failed", "下载响应不是 MP4 文件")
                if candidate["size"] and size != candidate["size"]:
                    raise ParseError("size_mismatch", "CDN 实际大小与视频元数据不一致")

                block_start = 0

                def read_at(offset, count):
                    nonlocal block, block_start
                    available = b""
                    if block_start <= offset < block_start + len(block):
                        relative = offset - block_start
                        available = block[relative:relative + count]
                    if len(available) == count:
                        return available

                    start = offset + len(available)
                    read_count = count - len(available)
                    if count <= 16:
                        # box 头紧挨着时共享一个小块。接近文件末尾可一次读到 moov。
                        left = size - start
                        read_count = left if left <= MP4_PROBE_TAIL_BYTES else MP4_PROBE_BLOCK_BYTES
                    block, _, _ = self._probe_range(final_url, start, min(size, start + read_count) - 1, total=size)
                    block_start = start
                    return available + block[:count - len(available)]

                media = inspect_mp4(read_at, size)
                video_track = _verified_video_track(media)
                expected_duration = float(candidate.get("duration_seconds") or 0)
                if expected_duration and abs(media["duration_seconds"] - expected_duration) > 1:
                    raise ParseError("identity_mismatch", "实际 MP4 时长与视频元数据不一致")
                _check_dimensions(candidate, video_track)
                candidate["width"], candidate["height"] = video_track["width"], video_track["height"]
                candidate["url"] = final_url
                return {"ok": True, "actual_size": size, **media}
            except (ParseError, ValueError, requests.RequestException, OSError) as exc:
                if _is_tls_error(exc):
                    raise _request_parse_error(exc, stage="媒体响应") from exc
                if isinstance(exc, ParseError) and exc.code in (
                        "upstream_forbidden", "upstream_rate_limited", "network_tls_error"):
                    # A TLS validation/handshake failure is a node configuration
                    # problem; trying every CDN mirror only repeats the same
                    # failure and would hide the actionable diagnosis.
                    raise
                all_incomplete = all_incomplete and isinstance(exc, ParseError) and exc.code == "incomplete_media"
                last = (_request_parse_error(exc, stage="媒体响应") if isinstance(exc, _REQUEST_ERRORS)
                        else exc)
        if all_incomplete and last is not None:
            raise last
        raise ParseError("probe_failed", f"所有视频地址校验失败：{last}")

    def parse(self, text: str, *, with_probe: bool = True, ignore_negative_cache: bool = False,
              scan_uncached_pages: bool = True, prefer_quality: str = "best",
              scan_timeout_seconds: float | None = None) -> dict:
        """解析原画链接；默认兼容 original/source，with_probe=True 时验证实际 MP4 文件。"""
        if not isinstance(with_probe, bool):
            raise ParseError("invalid_input", "with_probe 必须为布尔值")
        if prefer_quality not in ("original", "source", "best"):
            raise ParseError("invalid_input", "prefer_quality must be original, source, or best")
        if (scan_timeout_seconds is not None
                and (isinstance(scan_timeout_seconds, bool)
                     or not isinstance(scan_timeout_seconds, (int, float))
                     or not 0 < scan_timeout_seconds <= 3600)):
            raise ParseError("invalid_input", "scan_timeout_seconds 必须在 0 到 3600 秒之间")
        started = time.monotonic()
        aweme_id = self.resolve_id(text)
        use_link_cache = prefer_quality in ("original", "best")
        use_negative_cache = prefer_quality in ("original", "best")
        if not with_probe and not ignore_negative_cache and use_link_cache:
            visitor = self._link_cache_visitor()
            if visitor is not None:
                cached = load_recent_link(self.cache_dir, aweme_id, visitor, time.time())
                if cached is not None:
                    try:
                        cached_data = require_original_link(cached)
                    except ParseError:
                        pass
                    else:
                        cached_quality = cached_data.get("official_quality")
                        if (cached_data.get("aweme_id") == aweme_id
                                and (prefer_quality == "best" or cached_quality == prefer_quality)):
                            cached_data["cost_ms"] = round((time.monotonic() - started) * 1000)
                            return cached
        if (use_negative_cache and not ignore_negative_cache
                and self._load_negative(aweme_id, prefer_quality)):
            raise ParseError("source_unavailable",
                             "该作品近期官方目录未返回 quality=original 或 quality=source 档位"
                             "（负结果缓存 1 小时，可删除缓存后重试）")
        selected = None
        probe = None
        errors = []
        attempted_urls: set[str] = set()
        catalog_misses: dict[tuple, set[int]] = {}
        resume_catalog = False
        forbidden_retried = False
        last_error = None
        detail = None

        def should_retry(error: ParseError) -> bool:
            nonlocal forbidden_retried
            if prefer_quality == "source" and error.code == "source_unavailable":
                # source 模式只走快速下载档；整片目录没有 source 时重试不会改变结果。
                return False
            if error.code == "upstream_forbidden":
                if forbidden_retried:
                    return False
                forbidden_retried = True
            return error.code in RETRYABLE_PARSE_CODES

        for attempt in range(1, self.parse_attempts + 1):
            if attempt > 1:
                logger.info("parse_retry aweme_id=%s attempt=%d/%d reason=%s",
                            aweme_id, attempt, self.parse_attempts, last_error)
                if not resume_catalog:
                    try:
                        self._refresh_guest()
                    except ParseError as exc:
                        logger.warning("guest_refresh_failed aweme_id=%s reason=%s", aweme_id, exc.code)
            try:
                detail = self.detail(aweme_id)
            except ParseError as exc:
                last_error = exc
                resume_catalog = False
                if not should_retry(exc):
                    raise
                continue
            groups = self._source_stream_groups(
                detail, with_probe=with_probe, quick=(attempt > 1 and attempt < self.parse_attempts),
                scan_uncached_pages=scan_uncached_pages, catalog_misses=catalog_misses,
                prefer_quality=prefer_quality, scan_timeout_seconds=scan_timeout_seconds)
            try:
                for _, candidates in groups:
                    for candidate in candidates:
                        if not with_probe:
                            selected = candidate
                            break
                        fresh_urls = [url for url in candidate["urls"] if url not in attempted_urls]
                        if not fresh_urls:
                            continue
                        candidate["urls"] = fresh_urls
                        attempted_urls.update(fresh_urls)
                        try:
                            probe = self.probe(candidate)
                        except ParseError as exc:
                            if exc.code not in ("probe_failed", "incomplete_media"):
                                raise
                            errors.append(exc)
                            continue
                        selected = candidate
                        break
                    if selected is not None:
                        break
            except ParseError as exc:
                last_error = exc
                if not with_probe and isinstance(exc, _CatalogScanEmpty) and not resume_catalog:
                    break
                if not should_retry(exc):
                    raise
                # 用中间那轮的目录请求先补查，最后一轮仍按原方式刷新会话。
                resume_catalog = (not resume_catalog and attempt + 1 < self.parse_attempts
                                  and isinstance(exc, _CatalogScanIncomplete))
            finally:
                groups.close()
            if selected is not None:
                break
        if selected is None:
            if errors and all(exc.code == "incomplete_media" for exc in errors):
                raise ParseError("source_unavailable", "平台未返回同时包含音视频的单文件原画")
            if errors:
                raise ParseError("probe_failed", "获取原画失败：所有官方原画地址均未通过媒体校验："
                                 + "; ".join(map(str, errors)))
            if last_error is not None:
                # 只有整轮扫描确认没有原画档位时才记负缓存；网络/限流导致的
                # 不完整结果不能缓存，否则一次抖动会让作品一小时都无法重试。
                confirmed_negative = isinstance(last_error, (_CatalogScanEmpty, _NoOriginalRows))
                if use_negative_cache and confirmed_negative:
                    with _FID_CACHE_LOCK:
                        self._save_negative(aweme_id, prefer_quality)
                raise last_error
            raise ParseError("source_unavailable", "官方接口未返回可用原画")
        page = selected.pop("_catalog_page", None)
        if isinstance(page, int):
            with _FID_CACHE_LOCK:
                self._save_fid_page(aweme_id, page)
        result = {"code": 0, "msg": "原画解析成功", "data": {
            "aweme_id": aweme_id, "desc": detail.get("desc", ""),
            "author": (detail.get("author") or {}).get("nickname", ""),
            "share_url": f"https://www.douyin.com/video/{aweme_id}",
            "provider": "douyin-official-source", "url": selected["url"],
            "size_bytes": selected["size"], "width": selected["width"], "height": selected["height"],
            "duration_seconds": probe["duration_seconds"] if probe is not None else selected.get("duration_seconds"),
            "expires_at": selected["expires_at"],
            "source_selected": True, "fallback_used": False,
            "quality": selected["quality"], "official_quality": selected["official_quality"],
            "source_evidence": selected.get("source_evidence"),
            "level": selected["level"],
            "video_list": [selected], "probe": probe,
            "cost_ms": round((time.monotonic() - started) * 1000),
        }}

        data = require_original_link(result, with_probe=with_probe)
        if not with_probe and use_link_cache:
            self._remember_link(result, data)
        return result

    def download(self, result: dict, destination: Path,
                 max_bytes: int = 2 * 1024**3) -> dict:
        """仅下载已校验的单文件原画；过期或镜像不可用时顶多重新解析一次。"""
        data = require_single_original(result)
        if destination.exists():
            raise ParseError("file_exists", "目标文件已存在，请使用另一个输出文件名")

        def refresh():
            fresh = self.parse(data["aweme_id"])
            require_single_original(fresh)
            result.clear()
            result.update(fresh)

        expires = data.get("expires_at")
        refreshed = bool(expires and int(expires) <= time.time() + 5)
        if refreshed:
            refresh()
        try:
            return self._download_once(result, destination, max_bytes=max_bytes)
        except ParseError as exc:
            if refreshed or exc.code != "download_failed":
                raise
            refresh()
            return self._download_once(result, destination, max_bytes=max_bytes)

    def _download_once(self, result: dict, destination: Path,
                       max_bytes: int = 2 * 1024**3) -> dict:
        data = require_single_original(result)
        if destination.exists():
            raise ParseError("file_exists", "目标文件已存在，请使用另一个输出文件名")
        candidate = data["video_list"][0]
        destination.parent.mkdir(parents=True, exist_ok=True)
        urls = list(dict.fromkeys([result["data"]["url"], *candidate["urls"]]))
        errors = []
        for url in urls:
            temporary = None
            try:
                sha, md5, total = hashlib.sha256(), hashlib.md5(), 0
                with self._get(url) as response:
                    if response.status_code != 200:
                        raise ParseError("download_failed", f"CDN 返回 HTTP {response.status_code}")
                    header_md5 = _content_md5(response.headers)
                    official_md5 = candidate.get("file_hash") or header_md5
                    if ((official_md5 and (not isinstance(official_md5, str) or
                            not re.fullmatch(r"[0-9a-fA-F]{32}", official_md5))) or
                            (response.headers.get("Content-MD5") and header_md5 is None)):
                        raise ParseError("hash_mismatch", "官方文件 MD5 格式异常")
                    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=destination.name + ".",
                                                     suffix=".part", delete=False) as stream:
                        temporary = Path(stream.name)
                        try:
                            for chunk in response.iter_content(256 * 1024):
                                total += len(chunk)
                                if total > max_bytes or (candidate["size"] and total > candidate["size"]):
                                    raise ParseError("size_mismatch", "下载超过声明大小或设置上限")
                                stream.write(chunk)
                                sha.update(chunk)
                                md5.update(chunk)
                        except _REQUEST_ERRORS as exc:
                            raise _request_parse_error(exc, stage="媒体下载读取") from exc
                if total != candidate["size"]:
                    raise ParseError("size_mismatch", "下载文件大小与官方视频大小不一致")
                if official_md5 and md5.hexdigest() != official_md5.lower():
                    raise ParseError("hash_mismatch", "下载文件 MD5 与官方视频哈希不一致")
                media = inspect_file(temporary)
                video_track = _verified_video_track(media)
                expected_duration = float(candidate.get("duration_seconds") or 0)
                if expected_duration and abs(media["duration_seconds"] - expected_duration) > 1:
                    raise ParseError("identity_mismatch", "完整文件时长与视频元数据不一致")
                _check_dimensions(candidate, video_track)
                # 使用排他创建，避免覆盖用户文件；同目录临时文件校验完成后才复制到目标。
                import shutil
                with destination.open("xb") as stream, temporary.open("rb") as source:
                    try:
                        shutil.copyfileobj(source, stream, 1024 * 1024)
                    except BaseException:
                        stream.close()
                        destination.unlink(missing_ok=True)
                        raise
                record = {"path": str(destination.resolve()), "bytes": total, "md5": md5.hexdigest(),
                          "sha256": sha.hexdigest(), "official_hash_match": True if official_md5 else None,
                          "media": media}
                result["data"]["download"] = record
                return record
            except (_REQUEST_ERRORS + (ParseError,)) as exc:
                if _is_tls_error(exc):
                    raise _request_parse_error(exc, stage="媒体下载") from exc
                if isinstance(exc, ParseError) and exc.code == "network_tls_error":
                    raise
                errors.append(str(exc))
            finally:
                if temporary:
                    temporary.unlink(missing_ok=True)
        raise ParseError("download_failed", "所有下载地址失败：" + "; ".join(errors))
