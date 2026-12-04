"""本地解析缓存及直链有效期。"""

import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path


LINK_CACHE_TTL = 300
LINK_EXPIRY_MARGIN = 60


def cache_root() -> Path:
    override = os.environ.get("DOUYIN_CACHE_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "douyin-original-parser"


def expiry_seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    # Expiry values are Unix seconds. Reject millisecond timestamps.
    return parsed if math.isfinite(parsed) and 0 < parsed < 1e12 else None


def load_recent_link(cache_dir: Path, work_id: str, visitor: str, now: float) -> dict | None:
    path = cache_dir / "original_links.sqlite3"
    if not path.is_file():
        return None
    try:
        read_only = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(read_only, uri=True, timeout=0.1)) as db:
            row = db.execute("SELECT result FROM links WHERE work_id = ? AND visitor = ? AND expires_at > ?",
                             (work_id, visitor, now)).fetchone()
        return json.loads(row[0]) if row is not None else None
    except (OSError, ValueError, sqlite3.Error):
        return None


def save_recent_link(cache_dir: Path, work_id: str, visitor: str, result: dict,
                     expires_at: float, now: float) -> None:
    path = cache_dir / "original_links.sqlite3"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS links (
                work_id TEXT, visitor TEXT, expires_at REAL, result TEXT,
                PRIMARY KEY (work_id, visitor))""")
            db.execute("DELETE FROM links WHERE expires_at <= ?", (now,))
            db.execute("INSERT OR REPLACE INTO links (work_id, visitor, expires_at, result) VALUES (?, ?, ?, ?)",
                       (work_id, visitor, expires_at, json.dumps(result, ensure_ascii=False)))
    except (OSError, ValueError, sqlite3.Error):
        # A missing or unavailable cache must never prevent link lookup.
        pass
