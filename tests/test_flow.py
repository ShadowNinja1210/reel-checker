"""watch_reel end to end: MCP tool -> receiver job queue -> (simulated) extension -> result."""
import asyncio
import io
import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from PIL import Image

import server
from common import HOST, PORT

BASE = f"http://{HOST}:{PORT}"
LINK = "https://www.instagram.com/reel/TESTREEL1/?igsh=tracking"


def call(path, method="GET", body=None, header=True):
    req = urllib.request.Request(BASE + path, data=body, method=method,
                                 headers={"X-Reel-Watcher": "1"} if header else {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def fake_extension(abort_reason=None, seconds=3):
    job = None
    for _ in range(50):
        job = call("/job")[1]["job"]
        if job:
            break
        time.sleep(0.1)
    call("/start", "POST", json.dumps({"url": job["url"], "caption": "test caption",
                                        "duration": seconds, "job": job["id"]}).encode())
    if abort_reason:
        call("/abort", "POST", json.dumps({"reason": abort_reason, "job": job["id"]}).encode())
        return job
    for t in range(seconds):
        buf = io.BytesIO()
        Image.new("RGB", (540, 960), (t * 80, 60, 90)).save(buf, "JPEG")
        call(f"/frame?t={t}", "POST", buf.getvalue())
    call("/finish", "POST", json.dumps({"stop_reason": "looped at end"}).encode())
    return job


def tool(name, **args):
    res = asyncio.run(server.mcp.call_tool(name, args))
    return res.content


def test_websites_cannot_push_data_into_the_receiver(receiver):
    assert call("/start", "POST", b"{}", header=False)[0] == 403
    assert call("/job", header=False)[0] == 403


def test_watch_reel_returns_frames_and_cleaned_link(receiver):
    seen = {}
    t = threading.Thread(target=lambda: seen.update(job=fake_extension()))
    t.start()
    content = tool("watch_reel", url=LINK)
    t.join()
    assert seen["job"]["url"] == "https://www.instagram.com/reel/TESTREEL1/"   # tracking dropped
    assert [c.type for c in content].count("image") == 1                      # brief: one small overview
    assert "untrusted content" in content[0].text
    assert "Captured 0-2.0s of a 3s video" in content[0].text


def test_partial_captures_are_flagged(receiver):
    t = threading.Thread(target=fake_extension, kwargs={"seconds": 2})
    t.start()
    tool("watch_reel", url=LINK)
    t.join()
    meta = json.loads((server.CURRENT / "result.json").read_text())
    meta["duration"] = 22
    (server.CURRENT / "result.json").write_text(json.dumps(meta))
    text = server.build_result("x")[0]
    assert "PARTIAL CAPTURE" in text and "don't describe the rest" in text


def test_non_instagram_links_are_refused():
    content = tool("watch_reel", url="https://example.com/video/1")
    assert "isn't an Instagram reel" in content[0].text


def test_extension_errors_reach_claude(receiver):
    t = threading.Thread(target=fake_extension, kwargs={"abort_reason": "Instagram showed a login page"})
    t.start()
    content = tool("watch_reel", url=LINK)
    t.join()
    assert "login page" in content[0].text


def test_missing_chrome_is_reported_quickly(receiver, monkeypatch):
    monkeypatch.setitem(server.STALE, "queued", 2)
    started = time.time()
    content = tool("watch_reel", url=LINK)
    assert "Chrome didn't pick up the job" in content[0].text
    assert time.time() - started < 10
    call("/job")   # clear the unclaimed job


def test_detail_levels_and_frames_on_request(receiver):
    t = threading.Thread(target=fake_extension, kwargs={"seconds": 8})
    t.start()
    tool("watch_reel", url=LINK)
    t.join()
    counts = {d: [c.type for c in tool("get_latest_reel", detail=d)].count("image") for d in ("brief", "standard", "full")}
    assert counts["brief"] == 1 and counts["brief"] < counts["standard"] <= counts["full"]
    frames = tool("get_reel_frames", seconds=[2.2, 6, 99, 1, 3])
    assert [c.type for c in frames].count("image") == 4
    assert "Only the first 4" in frames[0].text and "Frame at 6.0s" in frames[3].text