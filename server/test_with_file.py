"""Test the pipeline on a video file you already have, without the browser extension.

    python test_with_file.py my_clip.mp4

The result lands in the same folder the MCP server reads, so you can then ask Claude
to call get_latest_reel and it will see this clip.
"""
import json
import math
import shutil
import sys
from pathlib import Path

import av

from common import CURRENT as OUT, set_status
from pipeline import process_capture


def main(path: str):
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "frames").mkdir(parents=True)

    frames, next_t, duration = [], 0.0, None
    with av.open(path) as container:
        stream = container.streams.video[0]
        if stream.duration and stream.time_base:
            duration = round(float(stream.duration * stream.time_base), 1)
        for frame in container.decode(stream):
            if frame.time is None or frame.time < next_t:
                continue
            name = f"{len(frames):04d}.jpg"
            frame.to_image().save(OUT / "frames" / name, quality=90)
            frames.append({"file": name, "t": round(frame.time, 2)})
            next_t = math.floor(frame.time) + 1.0   # one frame per second

    (OUT / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
    meta = {"url": str(Path(path).resolve()), "caption": "(local test file)", "duration": duration}
    (OUT / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    shutil.copy(path, OUT / f"audio{Path(path).suffix}")   # Whisper reads audio straight from the video

    result = process_capture(OUT)
    set_status("ready")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\nOpen {OUT / 'contact_sheet.jpg'} to see the contact sheet.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python test_with_file.py <video file>")
    main(sys.argv[1])
