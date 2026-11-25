"""批量解析抖音作品链接；修改 LINKS 即可更换目标。"""

import sys
from pathlib import Path

from original_parser import OriginalParser, ParseError
from original_parser.client import load_credentials, require_single_original, resolve_id_local

LINKS = ["https://www.douyin.com/video/7711529332425936164"]
DOWNLOAD = False
OUTPUT_DIR = Path(__file__).parent / "output"
COOKIE_FILE = None


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:] if argv is None else list(argv)
    if any(item.startswith("-") for item in argv):
        print("参数无效；只支持作品链接和作品 ID。", file=sys.stderr)
        return 2
    links = argv or LINKS
    cookies, user_agent = load_credentials(Path(COOKIE_FILE)) if COOKIE_FILE else (None, None)
    failed = False
    with OriginalParser(cookies=cookies, user_agent=user_agent,
                        auto_guest=COOKIE_FILE is None) as parser:
        for index, link in enumerate(links, 1):
            try:
                result = parser.parse(link)
                data = require_single_original(result)
                if DOWNLOAD:
                    target = OUTPUT_DIR / f"{data['aweme_id']}_source.mp4"
                    print(parser.download(result, target)["path"])
                else:
                    print(data["url"])
            except (ParseError, OSError, ValueError) as exc:
                failed = True
                try:
                    work, _ = resolve_id_local(link)
                except (ParseError, ValueError):
                    work = None
                label = work or f"第 {index} 个输入"
                code = exc.code if isinstance(exc, ParseError) else "local_error"
                print(f"{label}：未取得原画 [{code}]", file=sys.stderr)
    return 2 if failed else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, ParseError):
        print("无法初始化解析器，请检查本地配置。", file=sys.stderr)
        raise SystemExit(2)
