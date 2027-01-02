"""Mux the ordered, captioned scene clips with the verified voice in staging."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from audio_snapshot import snapshot
from final_audio import normalize_voice
from final_speech import verify_final
from video_format import VideoFormat, video_format


def prepare_clips(directory: Path, timing: Path, manifest: Path) -> int:
    scenes = json.loads(timing.read_bytes())
    members = json.loads(manifest.read_bytes())["items"]
    if not scenes or len(scenes) != len(members):
        raise ValueError("Expected one clip for every timed scene.")
    total = 0
    with (directory / "clips.ffconcat").open("w", encoding="ascii") as playlist:
        playlist.write("ffconcat version 1.0\n")
        for number, (scene, member) in enumerate(zip(scenes, members, strict=True), 1):
            if scene["id"] != member["id"]:
                raise ValueError(f"Clip {number} does not match the timed scene order.")
            frames = scene["data"]["frames"]
            if type(frames) is not int or frames < 1:
                raise ValueError(f"Invalid frame count for clip {number}.")
            name = f"{number}.mp4"
            # Only a private copy gets a generated concat-safe name. Close it before
            # the next scene so open descriptors do not grow with the collection.
            with snapshot(Path(member["path"]), directory) as private:
                (directory / name).hardlink_to(private)
            # Container durations are rounded to milliseconds, not frame boundaries.
            playlist.write(f"file {name}\nduration {frames / 30:.9f}\n")
            total += frames
    return total


def verify_frames(directory: Path, expected: int, profile: VideoFormat) -> None:
    # Decode every frame: neither a packet count nor an MP4 header proves playback.
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_frames",
            "-show_entries",
            "stream=time_base,width,height:frame=pts,width,height",
            "-of",
            "json",
            "final.mp4",
        ],
        cwd=directory,
        shell=False,
        capture_output=True,
        check=True,
    )
    probe = json.loads(result.stdout)
    frames = probe["frames"]
    if profile.name == "Long":
        width, height = profile.layout.width, profile.layout.height

        def wrong_size(data: dict[str, int]) -> bool:
            return (data["width"], data["height"]) != (width, height)

        if wrong_size(probe["streams"][0]) or any(map(wrong_size, frames)):
            raise ValueError(f"Expected {width}×{height} throughout the final.")
    if (
        result.stderr
        or probe["streams"][0]["time_base"] != "1/30"
        or len(frames) != expected
        or any(frame.get("pts") != index for index, frame in enumerate(frames))
    ):
        raise ValueError(f"Expected {expected} decoded frames at 30 fps without gaps.")


def assemble(profile: VideoFormat, *, reuse_speech: bool = False) -> None:
    inputs = json.loads(os.environ["REEL_INPUTS"])
    manifest = Path(json.loads(os.environ["REEL_COLLECTIONS"])["clip"])
    staging = Path(os.environ["REEL_STAGING"])
    with TemporaryDirectory(dir=staging) as scratch:
        directory = Path(scratch)
        frames = prepare_clips(directory, Path(inputs["timing"]), manifest)
        normalize_voice(Path(inputs["voice"]), directory / "voice.wav")
        subprocess.run(
            [
                *"ffmpeg -nostdin -v error -xerror -protocol_whitelist file".split(),
                *"-f concat -safe 1 -i clips.ffconcat -i voice.wav".split(),
                # One tick per frame absorbs sub-millisecond ffconcat rounding over many cuts.
                *"-map 0:v:0 -map 1:a:0 -c:v copy -video_track_timescale 30".split(),
                *"-c:a aac -b:a 192k -movflags +faststart final.mp4".split(),
            ],
            cwd=directory,
            shell=False,
            check=True,
        )
        verify_frames(directory, frames, profile)
        final = directory / "final.mp4"
        verify_final(
            final, Path(inputs["script"]), max_seconds=profile.decoder_seconds, reuse_speech=reuse_speech
        )
        final.replace(staging / "final.mp4")


if __name__ == "__main__":
    reuse = sys.argv[1:] == ["--reuse-speech"]
    profile = video_format([] if reuse else sys.argv[1:])
    try:
        assemble(profile, reuse_speech=reuse)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot assemble {profile.name}: {error}")
