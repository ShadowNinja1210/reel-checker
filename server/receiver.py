"""The localhost receiver the browser extension posts frames and audio to.

Runs as its own long-lived process, so it survives Claude Desktop starting and stopping
copies of the MCP server. server.py launches it automatically if it isn't running;
you can also run it yourself in a terminal to watch its log:

    venv\\Scripts\\python.exe receiver.py
"""
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.parse import parse_qs, urlparse

from PIL import Image

from common import CURRENT, DATA, HOST, PORT, canonical_reel_url, log, read_status, set_status
from pipeline import process_capture

lock = threading.Lock()
frames = []
pending_job = None   # {"id", "url", "created"} waiting for the extension to pick up
current_job = None   # id of the capture in progress (None for manual icon clicks)


def enqueue_job(url: str) -> dict:
    global pending_job
    clean = canonical_reel_url(url)
    if not clean:
        raise ValueError("Only Instagram reel or post links are supported")
    job = {"id": uuid.uuid4().hex[:12], "url": clean, "created": time.time()}
    with lock:
        pending_job = job   # a newer request replaces one that hasn't started yet
    set_status("queued", job=job["id"])
    log("job queued:", clean)
    timer = threading.Timer(CHROME_WAIT, _start_chrome_if_unclaimed, args=(job["id"],))
    timer.daemon = True
    timer.start()
    return job


CHROME_WAIT = 5  # seconds an unclaimed job waits before we try starting Chrome


def _settings() -> dict:
    try:
        return json.loads((Path(__file__).resolve().parent / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _start_chrome_if_unclaimed(job_id: str):
    """For links sent from your phone: if Chrome isn't running, nobody claims the job. Start it."""
    with lock:
        waiting = pending_job is not None and pending_job["id"] == job_id
    cfg = _settings()
    if not waiting or os.name != "nt" or not cfg.get("chrome_autostart", True):
        return
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    exe = next((p for p in candidates if p.exists()), None)
    if exe is None:
        log("Chrome isn't picking up the job and chrome.exe wasn't found")
        return
    args = [str(exe), "--disable-features=CalculateNativeWinOcclusion"]
    if cfg.get("chrome_profile_directory"):
        args.append(f"--profile-directory={cfg['chrome_profile_directory']}")
    subprocess.Popen(args, close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    log("Chrome wasn't picking up the job, so Reel Watcher started it")


def claim_job():
    global pending_job
    with lock:
        job, pending_job = pending_job, None
    if job:
        set_status("opening", job=job["id"])
        log("job claimed by extension:", job["url"])
    return job


def start_capture(meta: dict):
    global current_job
    with lock:
        current_job = meta.get("job")
        if CURRENT.exists():
            shutil.rmtree(CURRENT)
        (CURRENT / "frames").mkdir(parents=True)
        clean = {k: meta.get(k) for k in ("url", "caption", "duration", "playback_rate", "extension")}
        (CURRENT / "meta.json").write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
        frames.clear()
    set_status("capturing", job=current_job)
    log(f"capture started: {clean.get('url')} (extension {clean.get('extension') or '0.4.4 or older'})")


def save_frame(q: dict, body: bytes):
    img = Image.open(BytesIO(body)).convert("RGB")
    dpr = float(q.get("dpr", 1))
    x, y, w, h = (float(q.get(k, 0)) * dpr for k in ("x", "y", "w", "h"))
    box = (max(0, int(x)), max(0, int(y)), min(img.width, int(x + w)), min(img.height, int(y + h)))
    if box[2] - box[0] > 50 and box[3] - box[1] > 50:
        img = img.crop(box)  # keep only the video, not the whole page
    with lock:
        i = len(frames)
        name = f"{i:04d}.jpg"
        frames.append({"file": name, "t": round(float(q.get("t", i)), 2)})
    img.save(CURRENT / "frames" / name, quality=90)
    set_status("capturing", job=current_job)  # refreshes the timestamp so a dead capture can be detected


def _process(job):
    try:
        process_capture(CURRENT)
        set_status("ready", job=job)
        log("capture ready")
    except Exception as e:  # noqa: BLE001
        log("processing failed:", e)
        set_status("error", str(e), job=job)


def finish_capture(info: dict):
    with lock:
        (CURRENT / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
        meta_path = CURRENT / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        meta.update({k: info.get(k) for k in ("stop_reason", "restarts", "audio_segments") if k in info})
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    log(f"capture finished: {len(frames)} frames, last at {info.get('last_t')}s, "
        f"stopped: {info.get('stop_reason')}, restarts: {info.get('restarts')}, "
        f"audio segments: {info.get('audio_segments')}")
    set_status("processing", job=current_job)
    threading.Thread(target=_process, args=(current_job,), daemon=True).start()


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, code=200, payload=None):
        data = json.dumps(payload if payload is not None else {"ok": True}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/status":
            return self._reply(200, read_status())
        if path == "/job":
            if self.headers.get("X-Reel-Watcher") != "1":
                return self._reply(403, {"error": "forbidden"})
            return self._reply(200, {"job": claim_job()})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        # Websites can't send this custom header to localhost (it needs a CORS preflight
        # we never approve), so only the extension can push data in.
        if self.headers.get("X-Reel-Watcher") != "1":
            return self._reply(403, {"error": "forbidden"})
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            if url.path == "/start":
                start_capture(json.loads(body or b"{}"))
            elif url.path == "/frame":
                save_frame(q, body)
            elif url.path == "/audio":
                part = int(q.get("part", 0))
                (CURRENT / f"audio_{part:02d}.webm").write_bytes(body)
            elif url.path == "/finish":
                finish_capture(json.loads(body or b"{}"))
            elif url.path == "/abort":
                payload = json.loads(body or b"{}")
                reason = payload.get("reason", "unknown")
                set_status("error", f"Capture was interrupted: {reason}", job=payload.get("job") or current_job)
                log("capture aborted:", reason)
            elif url.path == "/job":
                job = enqueue_job(json.loads(body or b"{}").get("url", ""))
                return self._reply(200, {"job": job})
            else:
                return self._reply(404, {"error": "not found"})
            self._reply()
        except Exception as e:  # noqa: BLE001
            log("receiver error:", e)
            self._reply(500, {"error": str(e)})


def create_server():
    """Bind the receiver port. Returns None if another receiver already holds it."""
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        httpd = ThreadingHTTPServer((HOST, PORT), Receiver)
    except OSError as e:
        log(f"Port {PORT} is already in use, so a receiver is probably running already ({e}).")
        return None
    if read_status().get("status") in ("capturing", "processing"):
        set_status("error", "Receiver restarted during a capture. Click the extension icon again.")
    log(f"Reel Watcher receiver listening on http://{HOST}:{PORT}, data in {CURRENT}")
    return httpd


def main():
    httpd = create_server()
    if httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
