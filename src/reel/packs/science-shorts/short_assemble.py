"""Mux Short clips and check their speech without invalidating the Long assembler."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from assemble import prepare_clips, verify_frames
from final_audio import normalize_voice
from short_extract import verify_short
from video_format import video_format


def assemble_short() -> None:
    inputs = json.loads(os.environ["REEL_INPUTS"])
    manifest = Path(json.loads(os.environ["REEL_COLLECTIONS"])["clip"])
    staging = Path(os.environ["REEL_STAGING"])
    profile = video_format([])
    with TemporaryDirectory(dir=staging) as scratch:
        directory = Path(scratch)
        frames = prepare_clips(directory, Path(inputs["timing"]), manifest)
        normalize_voice(Path(inputs["voice"]), directory / "voice.wav")
        subprocess.run(
            [
                *"ffmpeg -nostdin -v error -xerror -protocol_whitelist file".split(),
                *"-f concat -safe 1 -i clips.ffconcat -i voice.wav".split(),
                # Match the scene frame clock when FFmpeg rounds concat durations.
                *"-map 0:v:0 -map 1:a:0 -c:v copy -video_track_timescale 30".split(),
                *"-c:a aac -b:a 192k -movflags +faststart final.mp4".split(),
            ],
            cwd=directory,
            shell=False,
            check=True,
        )
        verify_frames(directory, frames, profile)
        final = directory / "final.mp4"
        verify_short(final, Path(inputs["script"]))
        final.replace(staging / "final.mp4")


if __name__ == "__main__":
    try:
        assemble_short()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot assemble Short: {error}")
