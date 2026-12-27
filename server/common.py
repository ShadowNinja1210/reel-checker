"""Paths, the shared status file and URL checking, used by every Reel Watcher process."""
import json
import os
import re
import sys
import time
from pathlib import Path

HOST = "127.0.0.1"
# Overridable for the test suite. The extension always talks to 8765, so leave PORT alone otherwise.
PORT = int(os.environ.get("REEL_WATCHER_PORT", "8765"))
DATA = Path(os.environ.get("REEL_WATCHER_DATA", str(Path.home() / "reel-watcher-data")))
CURRENT = DATA / "current"
STATUS_FILE = DATA / "status.json"

# Only Instagram reels/posts can be opened automatically. Query strings (igsh, utm_...)
# are dropped so tracking parameters never reach Instagram from this tool.
_REEL_URL = re.compile(r"^(?:https?://)?(?:www\.)?instagram\.com/(reels?|p|tv)/([A-Za-z0-9_-]+)/?(?:[?#].*)?$")


def canonical_reel_url(url: str):
    """Return a clean https://www.instagram.com/<kind>/<id>/ URL, or None if not a reel/post link."""
    m = _REEL_URL.match((url or "").strip())
    if not m:
        return None
    kind = "reel" if m.group(1) in ("reel", "reels") else m.group(1)
    return f"https://www.instagram.com/{kind}/{m.group(2)}/"


def log(*args):
    # stdout is reserved for the MCP protocol, so all logging goes to stderr
    print(*args, file=sys.stderr, flush=True)


def set_status(status: str, error=None, job=None):
    DATA.mkdir(parents=True, exist_ok=True)
    STATUS_FILE.write_text(
        json.dumps({"status": status, "error": error, "job": job, "updated": time.time()}),
        encoding="utf-8",
    )


def read_status() -> dict:
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "idle", "error": None, "job": None, "updated": 0}
