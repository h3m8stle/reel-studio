"""Copy the owner's content-addressed take into staging, never into the pack."""

import json
import os
import re
import sys
import wave
from hashlib import file_digest
from pathlib import Path
from shutil import copyfileobj
from stat import S_ISREG

from video_format import VideoFormat, video_format


def verify_recording(actual_digest: str) -> None:
    if actual_digest != json.loads(os.environ["REEL_PARAMS"])["recording_sha256"]:
        sys.exit("Recording SHA-256 mismatch. Restore the original or update recording_sha256.")


def import_recording(profile: VideoFormat) -> None:
    digest = json.loads(os.environ["REEL_PARAMS"])["recording_sha256"]
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Set recording_sha256 to the lowercase SHA-256 of the PCM WAV recording.")
    root = os.environ.get("REEL_RECORDINGS", "")
    if not Path(root).is_absolute():
        raise ValueError("Set REEL_RECORDINGS to the absolute path of your local recording folder.")
    source = Path(root, f"{digest}.wav")
    if not source.is_file() or source.is_symlink():
        raise ValueError(f"Restore the original recording as a regular file at {source}.")
    target = Path(os.environ["REEL_STAGING"], "voice.wav")
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as take:
        if not S_ISREG(os.fstat(take.fileno()).st_mode):
            raise ValueError("Expected a regular recording file.")
        with target.open("wb") as output:
            copyfileobj(take, output)
    with target.open("rb") as snapshot:
        verify_recording(file_digest(snapshot, "sha256").hexdigest())
    with wave.open(str(target), "rb") as audio:
        frames = audio.getnframes()
        rate = audio.getframerate()
        if not frames or not profile.min_take_seconds * rate <= frames <= profile.max_take_seconds * rate:
            if profile.name == "Long":
                raise ValueError(
                    f"A Long needs a WAV of {profile.min_take_seconds}–{profile.max_take_seconds} seconds."
                )
            raise ValueError("A Short needs a nonempty WAV of at most 90 seconds.")
        audio.setpos(frames - 1)
        if len(audio.readframes(1)) != audio.getnchannels() * audio.getsampwidth():
            raise ValueError("Truncated WAV recording.")


if __name__ == "__main__":
    try:
        import_recording(video_format(sys.argv[1:]))
    except (OSError, ValueError, EOFError, wave.Error) as error:
        sys.exit(f"Cannot import PCM WAV: {error}")
