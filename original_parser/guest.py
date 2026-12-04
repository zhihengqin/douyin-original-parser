"""通过一个常驻匿名浏览器获取并刷新访客 Cookie。

浏览器第一次使用时以 detached 方式启动，之后通过 CDP 连接复用；连接断开
不会关闭浏览器。只有访客 Cookie 被拒绝或过期时，才在同一个浏览器里清空
Cookie 并重新访问首页。
"""

import contextlib
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from .cache import cache_root

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
UIFID_NAMES = ("uifid", "uifid_temp", "uifidtemp", "UIFID", "UIFID_TEMP", "UIFIDTEMP")
CACHE_SECONDS = 24 * 60 * 60
CACHE_ROOT = cache_root()
GUEST_CACHE_FILE = CACHE_ROOT / "guest.json"
BROWSER_STATE_FILE = CACHE_ROOT / "browser.json"
BROWSER_LOCK_FILE = CACHE_ROOT / "browser.lock"
BROWSER_PROFILE_DIR = CACHE_ROOT / "browser-profile"
GUEST_CACHE_MARGIN = 60
logger = logging.getLogger(__name__)
_lock = threading.Lock()
_cached_cookies: dict[str, str] = {}
_expires_at = 0.0
_failure: tuple[str, str] | None = None
_retry_after = 0.0


def _persistent_enabled() -> bool:
    return os.environ.get("DOUYIN_PERSISTENT_BROWSER", "1") != "0"


def _read_disk_guest() -> tuple[dict[str, str], str] | None:
    try:
        data = json.loads(GUEST_CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cookies = data.get("cookies")
    expires_at = data.get("expires_at")
    if not isinstance(cookies, dict) or not isinstance(expires_at, (int, float)):
        return None
    if expires_at <= time.time() + GUEST_CACHE_MARGIN:
        return None
    if not cookies.get("ttwid") or not any(cookies.get(name) for name in UIFID_NAMES):
        return None
    user_agent = data.get("user_agent")
    return ({str(key): str(value) for key, value in cookies.items()},
            str(user_agent) if isinstance(user_agent, str) and user_agent else USER_AGENT)


def _write_disk_guest(cookies: dict[str, str]):
    try:
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        temporary = GUEST_CACHE_FILE.with_name(GUEST_CACHE_FILE.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"cookies": cookies, "user_agent": USER_AGENT,
                                         "expires_at": time.time() + CACHE_SECONDS},
                                        ensure_ascii=False, separators=(",", ":")),
                             encoding="utf-8")
        os.replace(temporary, GUEST_CACHE_FILE)
        try:
            os.chmod(GUEST_CACHE_FILE, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def _clear_disk_guest():
    try:
        GUEST_CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _read_browser_state() -> dict | None:
    try:
        data = json.loads(BROWSER_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    port = data.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        return None
    return data


def _write_browser_state(port: int, pid: int):
    try:
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        temporary = BROWSER_STATE_FILE.with_name(BROWSER_STATE_FILE.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"port": port, "pid": pid,
                                         "created_at": int(time.time())},
                                        ensure_ascii=False, separators=(",", ":")),
                             encoding="utf-8")
        os.replace(temporary, BROWSER_STATE_FILE)
    except OSError:
        pass


def _remove_browser_state():
    try:
        BROWSER_STATE_FILE.unlink(missing_ok=True)
    except OSError:
        pass


@contextlib.contextmanager
def _browser_lock():
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    with open(BROWSER_LOCK_FILE, "a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version",
                                    timeout=1) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def _load_playwright():
    from .client import ParseError

    try:
        from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright
    except ImportError as exc:
        raise ParseError("guest_setup_required", "自动访客初始化需要 Playwright，请用当前解释器安装 requirements.txt，"
                         "再执行 python -m playwright install chromium") from exc
    shared_browsers = Path(__file__).resolve().parent.parent / ".browsers"
    if shared_browsers.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(shared_browsers))
    return Error, BrowserTimeout, sync_playwright


def _launch_browser() -> int:
    from .client import ParseError

    Error, _, sync_playwright = _load_playwright()
    try:
        with sync_playwright() as playwright:
            executable = playwright.chromium.executable_path
    except Error as exc:
        raise ParseError("guest_setup_required", "未安装 Chromium，请用当前解释器执行 "
                         "python -m playwright install chromium；Linux 部署请重新运行安装脚本") from exc
    profile = BROWSER_PROFILE_DIR
    try:
        profile.mkdir(parents=True, exist_ok=True)
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            (profile / name).unlink(missing_ok=True)
    except OSError:
        pass
    port = _free_port()
    arguments = [
        executable, "--headless=new", f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
        "--disable-gpu", "--disable-background-networking", "--disable-sync",
        "--disable-extensions", "--mute-audio", f"--user-agent={USER_AGENT}", "about:blank",
    ]
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        arguments.insert(1, "--no-sandbox")
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
               "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        options["creationflags"] = (subprocess.DETACHED_PROCESS
                                    | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(arguments, **options)
    except OSError as exc:
        raise ParseError("guest_initialization_failed", "常驻浏览器启动失败，请检查 Chromium 可执行文件") from exc
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if _cdp_alive(port):
            _write_browser_state(port, process.pid)
            logger.info("guest_browser_launch port=%s pid=%s", port, process.pid)
            return port
        time.sleep(0.25)
    try:
        process.kill()
    except OSError:
        pass
    raise ParseError("guest_initialization_failed", "常驻浏览器启动失败（CDP 端口未就绪）")


def _ensure_browser() -> int:
    with _browser_lock():
        state = _read_browser_state()
        if state is not None and _cdp_alive(state["port"]):
            logger.info("guest_browser_reuse port=%s", state["port"])
            return state["port"]
        _remove_browser_state()
        return _launch_browser()


def _cookies_from_context(context) -> dict[str, str]:
    return {cookie["name"]: cookie["value"]
            for cookie in context.cookies("https://www.douyin.com/")}


def _earn_guest_persistent(force: bool) -> dict[str, str]:
    from .client import ParseError

    Error, BrowserTimeout, sync_playwright = _load_playwright()
    port = _ensure_browser()
    stage = "browser_context"
    navigation_timed_out = False
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}")
            except Error as exc:
                raise ParseError("guest_initialization_failed",
                                 "常驻浏览器连接失败，请删除缓存目录后重试") from exc
            try:
                if browser.contexts:
                    context = browser.contexts[0]
                else:
                    context = browser.new_context(user_agent=USER_AGENT, locale="zh-CN",
                                                  timezone_id="Asia/Shanghai")
                if force:
                    context.clear_cookies()
                    logger.info("guest_browser_refresh port=%s", port)
                jar = _cookies_from_context(context)
                if not force and jar.get("ttwid") and any(jar.get(name) for name in UIFID_NAMES):
                    return jar
                pages = [page for page in context.pages if not page.is_closed()]
                page = pages[0] if pages else context.new_page()
                stage = "homepage_navigation"
                try:
                    page.goto("https://www.douyin.com/", wait_until="commit", timeout=20000)
                except BrowserTimeout:
                    navigation_timed_out = True
                stage = "guest_cookies"
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    jar = _cookies_from_context(context)
                    if jar.get("ttwid") and any(jar.get(name) for name in UIFID_NAMES):
                        return jar
                    page.wait_for_timeout(500)
            finally:
                browser.close()
    except Error as exc:
        network_error = re.search(r"\bnet::ERR_[A-Z0-9_]+\b", str(exc))
        reason = "，" + network_error.group(0) if network_error else ""
        raise ParseError("guest_initialization_failed",
                         f"无法完成抖音访客初始化（阶段={stage}{reason}），请检查浏览器运行依赖和网络；"
                         "可在本地浏览器确认抖音是否要求额外验证") from exc
    navigation_note = "首页导航超时，且" if navigation_timed_out else ""
    raise ParseError("guest_initialization_failed", navigation_note
                     + "抖音没有下发完整访客标识（ttwid 和 UIFID），可能需要额外验证；"
                     "请检查当前网络，或通过 --cookie-file 提供有效访客凭据")


def _earn_guest_once() -> dict[str, str]:
    from .client import ParseError

    Error, BrowserTimeout, sync_playwright = _load_playwright()
    stage = "browser_launch"
    navigation_timed_out = False
    logger.info("guest_browser_launch mode=ephemeral")
    try:
        with sync_playwright() as playwright:
            # 全新非持久上下文，不读取个人浏览器资料或已有登录状态。
            browser = playwright.chromium.launch(headless=True, channel="chromium", timeout=20000)
            try:
                stage = "browser_context"
                context = browser.new_context(user_agent=USER_AGENT, locale="zh-CN",
                                              timezone_id="Asia/Shanghai")
                page = context.new_page()
                stage = "homepage_navigation"
                try:
                    # 访客标识可能早于 DOMContentLoaded 下发；页面脚本或资源
                    # 挂起不应使已取得的标识失效，后面单独等待并检查 Cookie。
                    page.goto("https://www.douyin.com/", wait_until="commit", timeout=20000)
                except BrowserTimeout:
                    # 导航超时也必须检查同一匿名上下文，不能直接判访客失败。
                    # 真实网络错误、浏览器退出等仍交由外层处理。
                    navigation_timed_out = True
                stage = "guest_cookies"
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    jar = _cookies_from_context(context)
                    if jar.get("ttwid") and any(jar.get(name) for name in UIFID_NAMES):
                        return jar
                    page.wait_for_timeout(500)
            finally:
                browser.close()
    except Error as exc:
        if "Executable doesn't exist" in str(exc):
            raise ParseError("guest_setup_required", "未安装 Chromium，请用当前解释器执行 "
                             "python -m playwright install chromium；Linux 部署请重新运行安装脚本") from exc
        network_error = re.search(r"\bnet::ERR_[A-Z0-9_]+\b", str(exc))
        reason = "，" + network_error.group(0) if network_error else ""
        raise ParseError("guest_initialization_failed", f"无法完成抖音访客初始化（阶段={stage}{reason}），请检查浏览器运行依赖和网络；"
                         "可在本地浏览器确认抖音是否要求额外验证") from exc
    navigation_note = "首页导航超时，且" if navigation_timed_out else ""
    raise ParseError("guest_initialization_failed", navigation_note + "抖音没有下发完整访客标识（ttwid 和 UIFID），可能需要额外验证；"
                     "请检查当前网络，或通过 --cookie-file 提供有效访客凭据")


def _earn_guest(force: bool = False) -> dict[str, str]:
    from .client import ParseError

    if _persistent_enabled():
        try:
            return _earn_guest_persistent(force=force)
        except ParseError as exc:
            if exc.code == "guest_setup_required" or "常驻浏览器" in str(exc):
                logger.warning("guest_persistent_unavailable reason=%s", exc.code)
            else:
                raise
    return _earn_guest_once()


def stop_browser():
    """停止常驻浏览器并清除状态；下一次解析会按需重新启动。"""
    state = _read_browser_state()
    if state is not None:
        pid = state.get("pid")
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                os.kill(int(pid), 15)
        except (OSError, ValueError):
            pass
    _remove_browser_state()


def cached_guest() -> tuple[dict[str, str], str] | None:
    with _lock:
        if _cached_cookies and time.monotonic() < _expires_at:
            return dict(_cached_cookies), USER_AGENT
        disk = _read_disk_guest()
        if disk is not None:
            logger.info("guest_cache_disk_hit")
        return disk


def get_guest(rejected: dict | None = None, *, force: bool = False) -> tuple[dict[str, str], str]:
    """进程内只初始化一次；失效时只刷新同一个常驻浏览器，不重复启动进程。"""
    from .client import ParseError

    global _cached_cookies, _expires_at, _failure, _retry_after
    with _lock:
        if (not force and _cached_cookies and time.monotonic() < _expires_at
                and _cached_cookies != rejected):
            return dict(_cached_cookies), USER_AGENT
        if _failure and time.monotonic() < _retry_after:
            raise ParseError(*_failure)
        # 初始化失败也不继续复用刚被平台拒绝的访客信息。
        _cached_cookies = {}
        _expires_at = 0.0
        _clear_disk_guest()
        wanted_force = force or rejected is not None
        logger.info("guest_acquire force=%s", wanted_force)
        try:
            _cached_cookies = _earn_guest(force=wanted_force)
        except ParseError as exc:
            _failure = (exc.code, str(exc))
            _retry_after = time.monotonic() + 15
            raise
        _failure = None
        _retry_after = 0.0
        _expires_at = time.monotonic() + CACHE_SECONDS
        _write_disk_guest(_cached_cookies)
        return dict(_cached_cookies), USER_AGENT
