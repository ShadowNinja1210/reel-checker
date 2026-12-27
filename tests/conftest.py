"""Shared test setup. Tests never touch your real captures or a running receiver:
they use a temporary data folder and a free port, set before any project module is imported."""
import os
import socket
import sys
import tempfile
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


os.environ["REEL_WATCHER_DATA"] = tempfile.mkdtemp(prefix="reel-watcher-test-")
os.environ["REEL_WATCHER_PORT"] = str(_free_port())
sys.path.insert(0, str(SERVER_DIR))


class FakeWhisper:
    """Stands in for faster-whisper so tests don't download models. Records what it was given."""
    calls = []
    fail_on_cuda = False

    def __init__(self, name, device, compute_type):
        self.device = device
        FakeWhisper.calls.append(("load", name, device, compute_type))

    def transcribe(self, audio, vad_filter):
        FakeWhisper.calls.append(("transcribe", self.device, len(audio) / 16000))

        def segments():
            if self.device == "cuda" and FakeWhisper.fail_on_cuda:
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            yield types.SimpleNamespace(start=0.0, end=1.0, text="hello from the reel")

        return segments(), types.SimpleNamespace(language="en")


sys.modules["faster_whisper"] = types.SimpleNamespace(WhisperModel=FakeWhisper)


@pytest.fixture(autouse=True)
def reset_whisper():
    import pipeline

    FakeWhisper.calls.clear()
    FakeWhisper.fail_on_cuda = False
    pipeline._whisper.update(model=None, device=None)
    yield


@pytest.fixture(scope="session")
def receiver():
    """A real receiver running in this process on the test port."""
    import receiver as rcv

    httpd = rcv.create_server()
    assert httpd is not None, "test port already in use"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield rcv
    httpd.shutdown()


# ---------- synthetic media ----------

def write_opus_webm(path: Path, samples, sr: int = 48000):
    import av
    import numpy as np

    with av.open(str(path), "w", format="webm") as c:
        s = c.add_stream("libopus", rate=sr)
        s.layout = "mono"
        pts = 0
        for i in range(0, len(samples), 960):
            chunk = np.asarray(samples[i:i + 960], dtype=np.float32)
            if len(chunk) < 960:
                chunk = np.pad(chunk, (0, 960 - len(chunk)))
            f = av.AudioFrame.from_ndarray(chunk.reshape(1, -1), format="flt", layout="mono")
            f.sample_rate = sr
            f.pts = pts
            pts += 960
            for p in s.encode(f):
                c.mux(p)
        for p in s.encode():
            c.mux(p)


def beep_track(seconds: float = 4.0, sr: int = 48000):
    """A 0.2 s 440 Hz beep at the start of every second."""
    import numpy as np

    t = np.arange(int(sr * seconds)) / sr
    return np.where((t % 1.0) < 0.2, 0.5 * np.sin(2 * np.pi * 440 * t), 0.0)


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    """beep.webm (normal speed), beep_2x.webm (as Chrome records at 2x), frame.jpg."""
    from PIL import Image

    import pipeline

    d = tmp_path_factory.mktemp("media")
    write_opus_webm(d / "beep.webm", beep_track())
    fast = pipeline.load_audio(d / "beep.webm", sample_rate=48000, tempo=2.0)
    write_opus_webm(d / "beep_2x.webm", fast)
    Image.new("RGB", (540, 960), (90, 30, 120)).save(d / "frame.jpg")
    return d
