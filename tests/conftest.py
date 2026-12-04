import os
import tempfile

os.environ.setdefault("DOUYIN_CACHE_DIR",
                      tempfile.mkdtemp(prefix="douyin-original-parser-tests-"))
os.environ.setdefault("DOUYIN_PERSISTENT_BROWSER", "0")
