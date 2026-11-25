import argparse
import json
import logging
import sys
from pathlib import Path

import requests

from .client import OriginalParser, ParseError, load_credentials, require_single_original


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="抖音原画解析：官方取址、地址还原、完整 MP4 校验")
    parser.add_argument("url", help="视频链接、分享文案或作品 ID")
    parser.add_argument("--download", type=Path, help="保存已校验的单文件 MP4，不覆盖已有文件")
    parser.add_argument("--json", type=Path, dest="json_path", help="保存完整解析结果")
    parser.add_argument("--cookie-file", type=Path, help="Cookie 文件或 credentials.json")
    args = parser.parse_args(argv)
    try:
        cookies, user_agent = load_credentials(args.cookie_file) if args.cookie_file else (None, None)
        with OriginalParser(cookies=cookies, user_agent=user_agent,
                            auto_guest=args.cookie_file is None) as original_parser:
            result = original_parser.parse(args.url)
            data = require_single_original(result)
            if args.download:
                original_parser.download(result, args.download)
                data = require_single_original(result)
        if args.json_path:
            args.json_path.parent.mkdir(parents=True, exist_ok=True)
            args.json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(args.download if args.download else data["url"])
        return 0
    except (ParseError, OSError, ValueError, requests.RequestException) as exc:
        print(json.dumps({"code": getattr(exc, "code", "local_error"), "msg": str(exc), "data": None},
                         ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
