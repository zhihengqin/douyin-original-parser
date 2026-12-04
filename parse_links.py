"""批量解析抖音作品链接；支持链接级并发与共享缓存。"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from original_parser import OriginalParser, ParseError
from original_parser.client import (DEFAULT_CACHE_DIR, DEFAULT_CATALOG_WORKERS, UpstreamRequestRejected,
                                    compact_media_url, load_credentials, require_original_link, resolve_id_local)

LINKS = [
"https://www.douyin.com/video/7714760703944543542",
"https://www.douyin.com/video/7713768514447838514",
"https://www.douyin.com/video/7713904735157292342",
"https://www.douyin.com/video/7713628255126850870",
"https://www.douyin.com/video/7714202728490192171",
"https://www.douyin.com/video/7711028360075349275",
"https://www.douyin.com/video/7711453588962233619",
"https://www.douyin.com/video/7711565061709499689",
"https://www.douyin.com/video/7711048942028328219",
"https://www.douyin.com/video/7711048995694464306",
"https://www.douyin.com/video/7712667054536445226",
"https://www.douyin.com/video/7710434096819752242",
"https://www.douyin.com/video/7710312199394266395",
"https://www.douyin.com/video/7711434315174907163",
"https://www.douyin.com/video/7711421638482414890",
"https://www.douyin.com/video/7709700728125705508",
"https://www.douyin.com/video/7710309248084757802",
"https://www.douyin.com/video/7709924714096905515",
"https://www.douyin.com/video/7711788507211009289"
]
DOWNLOAD = False
OUTPUT_DIR = Path(__file__).parent / "output"
COOKIE_FILE = None
WORKERS = 2
CATALOG_WORKERS = DEFAULT_CATALOG_WORKERS
ATTEMPTS = 3


def _label(link, index):
    try:
        work, _ = resolve_id_local(link)
    except (ParseError, ValueError):
        work = None
    return work or f"第 {index} 个输入"


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="批量解析抖音原画链接")
    parser.add_argument("links", nargs="*", help="作品链接、分享文案或作品 ID")
    parser.add_argument("--workers", type=int, default=WORKERS,
                        help=f"同时解析的链接数（默认 {WORKERS}）")
    parser.add_argument("--catalog-workers", type=int, default=CATALOG_WORKERS,
                        help=f"单条链接的 fid 目录并发数（默认 {CATALOG_WORKERS}）")
    parser.add_argument("--attempts", type=int, default=ATTEMPTS,
                        help=f"单条链接的整体尝试次数（默认 {ATTEMPTS}）")
    parser.add_argument("--quick", action="store_true",
                        help="只查常规目录和精确缓存，未命中时直接返回 catalog_miss，不再执行 fid 扫描")
    parser.add_argument("--fresh", action="store_true",
                        help="忽略已缓存的成功直链和未命中结果，重新请求上游")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    links = args.links or LINKS
    cookies, user_agent = load_credentials(Path(COOKIE_FILE)) if COOKIE_FILE else (None, None)

    def parse_one(item, *, scan_uncached_pages):
        index, link = item
        try:
            with OriginalParser(cookies=cookies, user_agent=user_agent,
                                auto_guest=COOKIE_FILE is None,
                                catalog_workers=args.catalog_workers,
                                parse_attempts=args.attempts,
                                cache_dir=DEFAULT_CACHE_DIR) as original_parser:
                parse_options = {"with_probe": DOWNLOAD,
                                 "scan_uncached_pages": scan_uncached_pages}
                if args.fresh:
                    parse_options["ignore_negative_cache"] = True
                result = original_parser.parse(link, **parse_options)
                data = require_original_link(result, with_probe=DOWNLOAD)
                if DOWNLOAD:
                    target = OUTPUT_DIR / f"{data['aweme_id']}_source.mp4"
                    return index, "ok", original_parser.download(result, target)["path"], None, None
                return index, "ok", compact_media_url(data["url"]), None, None
        except (ParseError, OSError, ValueError) as exc:
            code = exc.code if isinstance(exc, ParseError) else "local_error"
            message = f"{_label(link, index)}：未取得原画 [{code}]"
            if (isinstance(exc, UpstreamRequestRejected)
                    or code in ("catalog_miss", "source_unavailable")):
                message += f" {exc}"
            return index, "error", None, message, code

    def run_phase(batch, *, scan_uncached_pages):
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {}
            work_futures = {}
            for index, link in batch:
                work = labels[index]
                future = work_futures.get(work)
                if future is None:
                    future = executor.submit(parse_one, (index, link),
                                             scan_uncached_pages=scan_uncached_pages)
                    work_futures[work] = future
                futures[index] = future
            return {index: future.result() for index, future in futures.items()}

    workers = max(1, min(int(args.workers), len(links) or 1))
    items = list(enumerate(links, 1))
    labels = {index: _label(link, index) for index, link in items}
    if workers > 1:
        with OriginalParser(auto_guest=False, cache_dir=DEFAULT_CACHE_DIR) as cache_reader:
            hints = cache_reader.fid_hint_work_ids()
        items.sort(key=lambda item: labels[item[0]] not in hints)
    # 第一阶段只走快速路径。整批处理完后，再集中扫描深层 fid，
    # 避免单条慢任务阻塞后续作品获得常规目录或缓存中的原画。
    outcomes = run_phase(items, scan_uncached_pages=False)
    if not args.quick:
        deferred = [item for item in items
                    if outcomes[item[0]][1] == "error" and outcomes[item[0]][4] == "catalog_miss"]
        if deferred:
            outcomes.update(run_phase(deferred, scan_uncached_pages=True))

    failed = False
    # 按输入顺序输出，避免两个阶段的完成顺序改变结果顺序。
    for index in labels:
        _, status, value, message, _ = outcomes[index]
        if status == "ok":
            print(value, flush=True)
        else:
            failed = True
            print(message, file=sys.stderr, flush=True)
    return 2 if failed else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, ParseError):
        print("无法初始化解析器，请检查本地配置。", file=sys.stderr)
        raise SystemExit(2)
