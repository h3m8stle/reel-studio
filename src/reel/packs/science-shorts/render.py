"""Rasterize one checked drawing, encode its silent clip and verify the closed file."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import category

from scenes import checked_layers
from style import PALETTES, unique_object
from video_format import Layout, video_format


def verify(directory: Path, frames: int, canvas: Layout) -> None:
    probe = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", "clip.mp4"], cwd=directory, shell=False
    )
    (stream,) = json.loads(probe)["streams"]
    expected = {
        "codec_name": "h264",
        "width": canvas.width,
        "height": canvas.height,
        "pix_fmt": "yuv420p",
        "avg_frame_rate": "30/1",
    }
    if any(stream[key] != value for key, value in expected.items()):
        raise ValueError(f"Expected a silent {canvas.width}×{canvas.height} H.264 clip at 30 fps.")
    # Count decoded frames, not the container's declared sample count.
    progress = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            "clip.mp4",
            "-progress",
            "pipe:1",
            "-fps_mode",
            "passthrough",
            "-f",
            "null",
            "-",
        ],
        cwd=directory,
        shell=False,
        text=True,
    )
    counts = [line for line in progress.splitlines() if line.startswith("frame=")]
    if not counts or counts[-1] != f"frame={frames}":
        raise ValueError(f"Expected {frames} decoded frames.")


def render(canvas: Layout) -> None:
    scene = json.loads(Path(os.environ["REEL_ITEM"]).read_bytes(), object_pairs_hook=unique_object)["data"]
    caption = scene["caption"]
    if (
        not isinstance(caption, str)
        or caption.count("\n") > 1
        or not all(line.strip() for line in caption.split("\n"))
        or any(category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in caption if char != "\n")
    ):
        raise ValueError("Expected one or two nonempty caption lines without control characters.")
    scene["layers"] = checked_layers(scene["layers"])
    frames, start_frame, end_frame = scene["frames"], scene["on"], scene["off"]
    if (
        not all(type(n) is int for n in (frames, start_frame, end_frame))
        or not 0 <= start_frame < end_frame <= frames
    ):
        raise ValueError("Invalid frame interval.")
    staging = Path(os.environ["REEL_STAGING"])
    with TemporaryDirectory(dir=staging) as scratch:
        directory = Path(scratch)
        scene["sky"] = PALETTES[scene["palette"]]
        scene["layout"] = canvas._asdict()
        (directory / "scene.json").write_text(json.dumps(scene), encoding="utf-8")
        subprocess.run(
            ["osascript", "-l", "JavaScript", str(Path.cwd() / "raster.js")],
            cwd=directory,
            shell=False,
            check=True,
        )
        still = ["-loop", "1", "-framerate", "30", "-i"]
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                *still,
                "off.png",
                *still,
                "on.png",
                "-filter_complex",
                f"overlay=enable='between(n,{start_frame},{end_frame - 1})'",
                "-frames:v",
                str(frames),
                "-an",
                "-c:v",
                "libx264",
                # A longer clip must not start with reordered DTS before a 1–2 frame predecessor.
                "-bf",
                "0",
                "-pix_fmt",
                "yuv420p",
                "-preset",
                "veryfast",
                "-movflags",
                "+faststart",
                "clip.mp4",
            ],
            cwd=directory,
            shell=False,
            check=True,
        )
        verify(directory, frames, canvas)
        (directory / "clip.mp4").replace(staging / "clip.mp4")


if __name__ == "__main__":
    try:
        render(video_format(sys.argv[1:]).layout)
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot render scene: {error}")
