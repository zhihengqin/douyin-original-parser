import argparse
import json
import logging
import sys
from pathlib import Path

import requests

from .client import (DEFAULT_CACHE_DIR, DEFAULT_CATALOG_WORKERS, DEFAULT_PARSE_ATTEMPTS,
                     OriginalParser, ParseError, compact_media_url, load_credentials, require_original_link,
                     require_single_original)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="提取抖音原画链接，支持下载及 MP4 校验")
    parser.add_argument("url", nargs="?", help="视频链接、分享文案或作品 ID")
    parser.add_argument("--download", type=Path, help="保存已校验的单文件 MP4，不覆盖已有文件")
    parser.add_argument("--json", type=Path, dest="json_path", help="保存完整解析结果")
    parser.add_argument("--cookie-file", type=Path, help="Cookie 文件或 credentials.json")
    parser.add_argument("--catalog-workers", type=int, default=DEFAULT_CATALOG_WORKERS,
                        help=f"内部 fid 目录的并发请求数（默认 {DEFAULT_CATALOG_WORKERS}）")
    parser.add_argument("--attempts", type=int, default=DEFAULT_PARSE_ATTEMPTS,
                        help=f"目录未返回原画时的整体尝试次数（默认 {DEFAULT_PARSE_ATTEMPTS}）")
    parser.add_argument("--quality", choices=("original", "source", "best"), default="best",
                        help="original=取 original/source 原画档（优先 original）；source=只取 source 档；best=自动选择（默认 best）")
    args = parser.parse_args(argv)
    if not args.url:
        parser.error("请提供视频链接")
    try:
        cookies, user_agent = load_credentials(args.cookie_file) if args.cookie_file else (None, None)
        with OriginalParser(cookies=cookies, user_agent=user_agent,
                            auto_guest=args.cookie_file is None,
                            catalog_workers=args.catalog_workers,
                            parse_attempts=args.attempts,
                            cache_dir=DEFAULT_CACHE_DIR) as original_parser:
            with_probe = args.download is not None
            result = original_parser.parse(args.url, with_probe=with_probe,
                                           prefer_quality=args.quality)
            data = require_original_link(result, with_probe=with_probe)
            if args.download:
                original_parser.download(result, args.download)
                data = require_single_original(result)
        url = compact_media_url(data["url"])
        if args.json_path:
            row = {**data["video_list"][0], "url": url}
            if "urls" in row:
                row["urls"] = [compact_media_url(candidate) for candidate in row["urls"]]
            result = {**result, "data": {**data, "url": url, "video_list": [row]}}
            args.json_path.parent.mkdir(parents=True, exist_ok=True)
            args.json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(args.download or url)
        return 0
    except (ParseError, OSError, ValueError, requests.RequestException) as exc:
        print(json.dumps({"code": getattr(exc, "code", "local_error"), "msg": str(exc), "data": None},
                         ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
