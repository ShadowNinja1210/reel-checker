"""Turns captured frames + audio into a contact sheet, a few keyframes and a transcript.

Everything here runs on your own machine. Nothing is uploaded anywhere.
"""
import json
import math
import os
import time
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

from common import log

# Token budget knobs (Claude counts roughly width * height / 750 tokens per image)
MAX_SHEET_EDGE = 1568          # longest side of the contact sheet
MAX_SHEET_PIXELS = 1_150_000   # ~1,530 tokens, under the 1,568 cap most models use
KEYFRAME_LONG_EDGE = 960       # a 9:16 keyframe becomes ~540x960, roughly 690 tokens
MAX_SHEET_CELLS = 24           # more frames than this are sampled evenly, so cells stay readable
SMALL_SHEET_PIXELS = 380_000   # the "brief" overview sheet: ~500 tokens
SMALL_SHEET_CELLS = 12
MAX_KEYFRAMES = 5
KEYFRAME_MIN_GAP = 3.0         # seconds; keyframes closer than this are near-duplicates
SCENE_THRESHOLD = 18.0         # mean pixel difference (0-255) that counts as a scene change
GRID_COLS = 6
TRANSCRIPT_CHUNK = 20.0        # seconds of speech per timestamped paragraph



def load_frames(folder: Path):
    index = json.loads((folder / "frames.json").read_text(encoding="utf-8"))
    frames = []
    last_t = None
    for item in index:
        path = folder / "frames" / item["file"]
        t = float(item["t"])
        # Skip frames grabbed while the video was still stuck loading (same moment repeated).
        if not path.exists() or (last_t is not None and t < last_t + 0.5):
            continue
        frames.append((t, Image.open(path).convert("RGB")))
        last_t = t
    return frames


def diff_score(a: Image.Image, b: Image.Image) -> float:
    small = (64, 64)
    ga = a.convert("L").resize(small)
    gb = b.convert("L").resize(small)
    return ImageStat.Stat(ImageChops.difference(ga, gb)).mean[0]


def pick_keyframes(frames):
    """First frame plus the biggest scene changes, spread out. Falls back to evenly spaced picks."""
    if not frames:
        return []
    times = [t for t, _ in frames]
    min_gap = max(KEYFRAME_MIN_GAP, (times[-1] - times[0]) / 10)
    scores = [(i, diff_score(frames[i - 1][1], frames[i][1])) for i in range(1, len(frames))]
    chosen = [0]
    for i, score in sorted(scores, key=lambda x: -x[1]):
        if score < SCENE_THRESHOLD or len(chosen) >= MAX_KEYFRAMES:
            break
        if all(abs(times[i] - times[c]) >= min_gap for c in chosen):
            chosen.append(i)
    chosen.sort()
    if len(chosen) == 1 and len(frames) > 2:
        # one continuous shot: take 3 evenly spaced frames so detail isn't lost
        n = 3
        chosen = sorted({round(k * (len(frames) - 1) / (n - 1)) for k in range(n)})
    return chosen


def fit(img: Image.Image, long_edge: int) -> Image.Image:
    w, h = img.size
    scale = min(1.0, long_edge / max(w, h))
    if scale >= 1.0:
        return img.copy()
    return img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)   # Pillow 10.1+
    except TypeError:
        return ImageFont.load_default()


def label(img: Image.Image, text: str):
    draw = ImageDraw.Draw(img)
    size = max(12, img.width // 9)
    font = _font(size)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    pad = max(2, size // 5)
    draw.rectangle((0, 0, right - left + 2 * pad, bottom - top + 2 * pad), fill=(0, 0, 0))
    draw.text((pad - left, pad - top), text, fill=(255, 230, 0), font=font)


def build_contact_sheet(frames, max_pixels: int = MAX_SHEET_PIXELS, max_cells: int = MAX_SHEET_CELLS) -> Image.Image:
    if len(frames) > max_cells:   # sample evenly across the reel instead of shrinking every frame
        frames = [frames[round(k * (len(frames) - 1) / (max_cells - 1))] for k in range(max_cells)]
    n = len(frames)
    cols = min(GRID_COLS, n)
    rows = math.ceil(n / cols)
    fw, fh = frames[0][1].size
    aspect = fw / fh
    cell_w = min(
        MAX_SHEET_EDGE / cols,
        MAX_SHEET_EDGE * aspect / rows,
        math.sqrt(max_pixels * aspect / (cols * rows)),
    )
    cell_w = max(16, int(cell_w))
    cell_h = max(16, int(cell_w / aspect))
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (20, 20, 20))
    for i, (t, img) in enumerate(frames):
        cell = img.resize((cell_w, cell_h), Image.LANCZOS)
        label(cell, f"{t:.0f}s")
        sheet.paste(cell, ((i % cols) * cell_w, (i // cols) * cell_h))
    return sheet


SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"


def settings() -> dict:
    """settings.json next to this file, overridable by WHISPER_MODEL / WHISPER_DEVICE env vars."""
    cfg = {"whisper_model": "small", "whisper_device": "auto"}
    try:
        cfg.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    cfg["whisper_model"] = os.environ.get("WHISPER_MODEL", cfg["whisper_model"])
    cfg["whisper_device"] = os.environ.get("WHISPER_DEVICE", cfg["whisper_device"]).lower()
    return cfg


def _atempo_steps(tempo: float):
    """Split a tempo change into atempo filters that each stay inside FFmpeg's safe 0.5-2.0 range."""
    steps = []
    while tempo < 0.5:
        steps.append(0.5)
        tempo /= 0.5
    while tempo > 2.0:
        steps.append(2.0)
        tempo /= 2.0
    if abs(tempo - 1.0) > 1e-3:
        steps.append(tempo)
    return steps


def load_audio(path: Path, sample_rate: int = 16000, tempo: float = 1.0):
    """Decode any audio/video file to 16 kHz mono float32, which is what Whisper expects.

    tempo < 1 slows the audio down without changing pitch. A reel captured at 2x playback is
    loaded with tempo=0.5, so Whisper hears normal-speed speech and its timestamps match the video.
    """
    import av
    import numpy as np

    chunks = []
    with av.open(str(path)) as container:
        if not container.streams.audio:
            return None
        stream = container.streams.audio[0]
        graph = av.filter.Graph()
        chain = [graph.add_abuffer(template=stream)]
        for step in _atempo_steps(tempo):
            chain.append(graph.add("atempo", f"{step:.6f}"))
        chain.append(graph.add("aresample", str(sample_rate)))
        chain.append(graph.add("aformat", "sample_fmts=s16:channel_layouts=mono"))
        chain.append(graph.add("abuffersink"))
        for a, b in zip(chain, chain[1:]):
            a.link_to(b)
        graph.configure()

        def drain():
            while True:
                try:
                    out = graph.pull()
                except (BlockingIOError, EOFError, av.error.BlockingIOError, av.error.EOFError):
                    return
                chunks.append(out.to_ndarray().reshape(-1))

        for frame in container.decode(stream):
            frame.pts = None   # let the filter graph keep its own timeline
            graph.push(frame)
            drain()
        graph.push(None)       # flush
        drain()
    if not chunks:
        return None
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def _add_nvidia_dll_dirs():
    """On Windows, make the CUDA DLLs from the nvidia-* pip packages findable by CTranslate2."""
    if os.name != "nt":
        return
    import site
    import sys

    roots = set(site.getsitepackages()) | {os.path.join(sys.prefix, "Lib", "site-packages")}
    try:
        roots.add(site.getusersitepackages())
    except Exception:  # noqa: BLE001
        pass
    for root in roots:
        for bin_dir in Path(root).glob("nvidia/*/bin"):
            try:
                os.add_dll_directory(str(bin_dir))
            except OSError:
                continue
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


_whisper = {"model": None, "device": None}


def _load_model(device: str):
    from faster_whisper import WhisperModel

    name = settings()["whisper_model"]
    compute = "float16" if device == "cuda" else "int8"
    log(f"Loading Whisper '{name}' on {device.upper()} ({compute}); downloads once on first use...")
    _whisper["model"] = WhisperModel(name, device=device, compute_type=compute)
    _whisper["device"] = device


def _pick_device() -> str:
    wanted = settings()["whisper_device"]
    if wanted in ("cpu", "cuda"):
        return wanted
    try:
        import ctranslate2

        return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    except Exception:  # noqa: BLE001
        return "cpu"


def _run_whisper(audio):
    segments, info = _whisper["model"].transcribe(audio, vad_filter=True)
    return list(segments), info   # CUDA errors surface while iterating, so do it here


def transcribe_segments(folder: Path, playback_rate: float = 1.0, max_seconds=None):
    """Returns (language, [(start, end, text), ...]) or (None, []) when there's no usable audio."""
    import numpy as np

    files = [p for p in sorted(folder.glob("audio*")) if p.is_file() and p.stat().st_size > 1000]
    if not files:
        return None, []
    tempo = 1.0 / max(0.25, float(playback_rate or 1.0))
    pieces = []
    for f in files:
        part = load_audio(f, tempo=tempo)
        log(f"Audio part {f.name}: {0 if part is None else len(part) / 16000:.1f}s after restoring normal speed")
        if part is not None:
            pieces.append(part)
    if not pieces:
        log("No usable audio; skipping transcript")
        return None, []
    audio = np.concatenate(pieces)
    if max_seconds:
        # Drop anything recorded after the reel looped back to its start.
        audio = audio[: int(max_seconds * 16000)]
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        log("faster-whisper is not installed; skipping transcript")
        return None, []

    _add_nvidia_dll_dirs()
    if _whisper["model"] is None:
        device = _pick_device()
        try:
            _load_model(device)
        except Exception as e:  # noqa: BLE001
            if device != "cuda":
                raise
            log(f"GPU Whisper unavailable ({e}); falling back to CPU")
            _load_model("cpu")
    started = time.time()
    try:
        segments, info = _run_whisper(audio)
    except Exception as e:  # noqa: BLE001
        if _whisper["device"] != "cuda":
            raise
        log(f"GPU transcription failed ({e}); falling back to CPU. Check the CUDA libraries (see README).")
        _load_model("cpu")
        segments, info = _run_whisper(audio)
    log(f"Transcribed {len(audio) / 16000:.0f}s of audio on {_whisper['device'].upper()} in {time.time() - started:.1f}s")
    return info.language, [(round(x.start, 1), round(x.end, 1), x.text.strip()) for x in segments if x.text.strip()]


def compact_transcript(language, segments, chunk: float = TRANSCRIPT_CHUNK) -> str:
    """One timestamp per ~20 s paragraph instead of one per line: same words, far fewer tokens."""
    if not segments:
        return ""
    paragraphs, start, words = [], None, []
    for seg_start, _, text in segments:
        if start is None or seg_start >= start + chunk:
            if words:
                paragraphs.append((start, " ".join(words)))
            start, words = seg_start, []
        words.append(text)
    paragraphs.append((start, " ".join(words)))
    body = "\n".join(f"[{int(t // 60)}:{int(t % 60):02d}] {text}" for t, text in paragraphs)
    return f"(language: {language})\n{body}"


def transcribe(folder: Path, playback_rate: float = 1.0, max_seconds=None) -> str:
    return compact_transcript(*transcribe_segments(folder, playback_rate, max_seconds))


def process_capture(folder) -> dict:
    folder = Path(folder)
    meta_path = folder / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    frames = load_frames(folder)
    if not frames:
        raise RuntimeError("No frames were captured")

    build_contact_sheet(frames).save(folder / "contact_sheet.jpg", quality=85)
    build_contact_sheet(frames, SMALL_SHEET_PIXELS, SMALL_SHEET_CELLS).save(folder / "contact_sheet_small.jpg", quality=85)

    keyframes = []
    for k, i in enumerate(pick_keyframes(frames)):
        t, img = frames[i]
        name = f"keyframe_{k}.jpg"
        fit(img, KEYFRAME_LONG_EDGE).save(folder / name, quality=85)
        keyframes.append({"file": name, "t": round(t, 1)})

    language, segments = transcribe_segments(
        folder, meta.get("playback_rate") or 1.0,
        max_seconds=(meta["duration"] - frames[0][0] + 0.3)
        if isinstance(meta.get("duration"), (int, float)) and meta["duration"] > 0 else None,
    )
    result = {
        **meta,
        "frame_count": len(frames),
        "covered_seconds": round(frames[-1][0], 1),
        "contact_sheet": "contact_sheet.jpg",
        "contact_sheet_small": "contact_sheet_small.jpg",
        "keyframes": keyframes,
        "transcript": compact_transcript(language, segments),
        "segments": segments,
    }
    (folder / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
