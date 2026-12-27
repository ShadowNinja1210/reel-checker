import json
import shutil

import numpy as np
from PIL import Image

import pipeline
from conftest import FakeWhisper


def make_capture(folder, times, duration=None, rate=1, colors=None):
    (folder / "frames").mkdir(parents=True)
    index = []
    for i, t in enumerate(times):
        color = colors[i] if colors else (i * 9 % 255, 80, 120)
        Image.new("RGB", (540, 960), color).save(folder / "frames" / f"{i:04d}.jpg")
        index.append({"file": f"{i:04d}.jpg", "t": t})
    (folder / "frames.json").write_text(json.dumps(index))
    (folder / "meta.json").write_text(json.dumps({"duration": duration, "playback_rate": rate}))


def test_contact_sheet_stays_inside_the_token_budget():
    frames = [(float(i), Image.new("RGB", (1080, 1920))) for i in range(60)]
    sheet = pipeline.build_contact_sheet(frames)
    assert max(sheet.size) <= pipeline.MAX_SHEET_EDGE
    assert sheet.width * sheet.height <= pipeline.MAX_SHEET_PIXELS


def test_keyframes_land_on_scene_cuts():
    colors = [(200, 40, 40)] * 7 + [(40, 160, 60)] * 7 + [(40, 60, 200)] * 6
    frames = [(float(i), Image.new("RGB", (540, 960), c)) for i, c in enumerate(colors)]
    assert pipeline.pick_keyframes(frames) == [0, 7, 14]


def test_duplicate_loading_frames_are_dropped(tmp_path):
    make_capture(tmp_path, [0.02, 0.05, 0.05, 0.19, 1.3, 2.14, 3.13])
    assert [round(t, 2) for t, _ in pipeline.load_frames(tmp_path)] == [0.02, 1.3, 2.14, 3.13]


def test_2x_audio_is_restored_to_normal_speed_and_pitch(media):
    audio = pipeline.load_audio(media / "beep_2x.webm", tempo=0.5)
    assert abs(len(audio) / 16000 - 4.0) < 0.15          # original was 4 s
    loud = np.abs(audio) > 0.1
    onsets = [i / 16000 for i in range(1, len(loud)) if loud[i] and not loud[max(0, i - 800):i].any()]
    assert all(abs(a - b) < 0.12 for a, b in zip(onsets, [0, 1, 2, 3]))
    seg = audio[800:2400]
    freq = np.argmax(np.abs(np.fft.rfft(seg))) * 16000 / len(seg)
    assert abs(freq - 440) < 15


def test_audio_parts_are_joined_and_trimmed_to_the_reel(tmp_path, media):
    make_capture(tmp_path, [0.0, 1.0, 2.0, 3.0, 4.0, 4.9], duration=5.0, rate=2)
    shutil.copy(media / "beep_2x.webm", tmp_path / "audio_00.webm")
    shutil.copy(media / "beep_2x.webm", tmp_path / "audio_01.webm")
    result = pipeline.process_capture(tmp_path)
    seconds = [c[2] for c in FakeWhisper.calls if c[0] == "transcribe"][0]
    assert abs(seconds - 5.3) < 0.05                     # 2 x 3.9 s joined, then cut to 5.0 + 0.3
    assert result["transcript"].endswith("hello from the reel")
    assert result["covered_seconds"] == 4.9


def test_falls_back_to_cpu_when_cuda_libraries_are_missing(tmp_path, media, monkeypatch):
    import sys
    import types

    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_cuda_device_count=lambda: 1))
    FakeWhisper.fail_on_cuda = True
    shutil.copy(media / "beep.webm", tmp_path / "audio_00.webm")
    text = pipeline.transcribe(tmp_path)
    loads = [c[2] for c in FakeWhisper.calls if c[0] == "load"]
    assert loads == ["cuda", "cpu"]
    assert "hello from the reel" in text


def test_capture_without_audio_still_works(tmp_path):
    make_capture(tmp_path, [0.0, 1.0, 2.0], duration=3.0)
    result = pipeline.process_capture(tmp_path)
    assert result["transcript"] == ""
    assert (tmp_path / "contact_sheet.jpg").exists()


def test_long_reels_are_sampled_so_sheet_cells_stay_readable():
    frames = [(float(i), Image.new("RGB", (540, 960))) for i in range(119)]
    big = pipeline.build_contact_sheet(frames)
    small = pipeline.build_contact_sheet(frames, pipeline.SMALL_SHEET_PIXELS, pipeline.SMALL_SHEET_CELLS)
    assert big.width // 6 >= 150                      # 24 cells at ~160 px wide, not 119 at ~75 px
    assert small.width * small.height / 750 <= 520    # the brief overview costs ~500 tokens


def test_keyframes_are_spread_out():
    colors = [(i * 40 % 255, 50, 50) for i in range(30)]   # a "cut" every second
    frames = [(float(i), Image.new("RGB", (540, 960), c)) for i, c in enumerate(colors)]
    times = [frames[i][0] for i in pipeline.pick_keyframes(frames)]
    assert all(b - a >= pipeline.KEYFRAME_MIN_GAP for a, b in zip(times, times[1:]))


def test_compact_transcript_keeps_every_word_with_fewer_timestamps():
    segments = [(i * 2.0, i * 2.0 + 2, f"line {i}.") for i in range(30)]
    text = pipeline.compact_transcript("en", segments)
    assert all(f"line {i}." in text for i in range(30))
    assert text.count("[") == 3                       # 60 s of speech -> 3 paragraphs
    assert text.splitlines()[1].startswith("[0:00]") and text.splitlines()[3].startswith("[0:40]")
