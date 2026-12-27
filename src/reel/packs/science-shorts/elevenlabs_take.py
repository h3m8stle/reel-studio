"""Record a currently approved science narration, outside of reel tick."""

import http.client
import json
import os
import re
import subprocess
import wave
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
from hashlib import file_digest, sha256
from io import BufferedReader
from pathlib import Path
from shutil import which
from stat import S_ISREG
from tempfile import TemporaryDirectory

import click
from script_text import read_script
from video_format import VideoFormat, video_format

from reel.artifacts import open_artifact_nofollow
from reel.channel import ReelError, find_channel, independent_file, open_directory_nofollow
from reel.stage_environment import require_outside_stage
from reel.storage import write_atomically
from reel.video import VideoSettings, find_video, video_status

OUTPUT_FORMAT = "mp3_44100_128"
SAMPLE_RATE = 48000
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_SCRIPT_BYTES = 64 * 1024
DIGEST = re.compile(rb"[0-9a-f]{64}")
PROVIDER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
RECOVERY_ERROR = "The prior take or receipt is missing or changed. Restore it; no request was sent."


@dataclass(frozen=True)
class ApprovedScript:
    digest: str
    narration: str
    profile: VideoFormat


def approved_script(root: Path, video_name: str, revision: str) -> ApprovedScript:
    video = find_video(root, video_name)
    if video.resolve() != video:
        raise ReelError("The video path must not use a symbolic link.")
    settings = VideoSettings.read(independent_file(video / "video.yaml", "Video settings"))
    match settings.pipeline:
        case "science-shorts.short":
            profile = video_format([])
        case "science-shorts.long":
            profile = video_format(["--long"])
        case _:
            raise ReelError("Choose a video using science-shorts.short or science-shorts.long.")

    independent_file(video / "state.json", "Video state")
    status = video_status(root, video_name)
    gate = next((review for review in status.gates if review.id == "g2"), None)
    if (
        status.error
        or status.deferred
        or gate is None
        or gate.status != "approved"
        or gate.revision != revision
        or status.stages[gate.stage].status != "complete"
    ):
        raise ReelError("G2 is not currently approved at that exact revision. Run reel gate show VIDEO g2.")
    digest = gate.artifact_hashes.get("script")
    if digest is None or digest.kind != "file":
        raise ReelError("The approved G2 revision has no script file.")
    with os.fdopen(open_artifact_nofollow(root, gate.paths["script"].relative_to(root)), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ReelError("The approved G2 script must be an independent file.")
        script = stream.read(MAX_SCRIPT_BYTES + 1)
    if len(script) > MAX_SCRIPT_BYTES or sha256(script).hexdigest() != digest.official:
        raise ReelError("The G2 script is too large or no longer matches the approved snapshot.")
    try:
        narration = read_script(script.decode("utf-8")).spoken.strip()
    except ValueError:
        raise ReelError("The approved G2 script does not contain valid science narration.") from None
    return ApprovedScript(digest.official, narration, profile)


def download_speech(narration: str, voice_id: str, model_id: str, target: Path) -> None:
    key = os.environ.get("ELEVENLABS_API_KEY", "")
    if not re.fullmatch(r"[!-~]+", key):
        raise ReelError("Set ELEVENLABS_API_KEY to a valid key before requesting a new take.")
    body = json.dumps({"text": narration, "model_id": model_id}).encode()
    # HTTPSConnection verifies certificates by default and neither follows redirects nor retries POST.
    try:
        with closing(http.client.HTTPSConnection("api.elevenlabs.io", timeout=60)) as connection:
            connection.request(
                "POST",
                f"/v1/text-to-speech/{voice_id}?output_format={OUTPUT_FORMAT}",
                body=body,
                headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
            )
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ReelError(f"ElevenLabs returned HTTP {response.status}; no automatic retry.")
                remaining = MAX_AUDIO_BYTES
                expected = response.length
                if expected is not None and expected > remaining:
                    raise ReelError("ElevenLabs audio exceeded the 8 MiB limit.")
                with target.open("wb") as output:
                    while chunk := response.read(min(64 * 1024, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ReelError("ElevenLabs audio exceeded the 8 MiB limit.")
                        output.write(chunk)
                received = MAX_AUDIO_BYTES - remaining
                if not received or (expected is not None and received != expected):
                    raise ReelError("ElevenLabs returned empty or incomplete audio.")
    except (OSError, http.client.HTTPException):
        raise ReelError("Could not receive ElevenLabs audio over HTTPS; no automatic retry.") from None


def normalize_take(ffmpeg: str, directory: Path, profile: VideoFormat) -> None:
    # Decode one second past the limit so an overlong take is rejected, never silently trimmed.
    try:
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-xerror",
                "-f",
                "mp3",
                "-i",
                "speech.mp3",
                "-map",
                "0:a:0",
                "-t",
                str(profile.max_take_seconds + 1),
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                "take.wav",
            ],
            cwd=directory,
            env={name: value for name, value in os.environ.items() if name != "ELEVENLABS_API_KEY"},
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        raise ReelError("FFmpeg could not decode the ElevenLabs response as MP3.") from None


@contextmanager
def regular_file(path: Path, flags: int = os.O_RDONLY) -> Iterator[BufferedReader]:
    with open(os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "rb") as stream:
        if not S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ReelError("Expected a regular file in the recording store.")
        yield stream


def wav_digest(path: Path, profile: VideoFormat) -> str:
    try:
        with regular_file(path) as stream:
            with wave.open(stream, "rb") as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, SAMPLE_RATE):
                    raise ReelError("Expected mono 48 kHz 16-bit PCM WAV.")
                frames = audio.getnframes()
                if not frames or not (
                    profile.min_take_seconds * SAMPLE_RATE <= frames <= profile.max_take_seconds * SAMPLE_RATE
                ):
                    if profile.min_take_seconds:
                        limits = f"{profile.min_take_seconds}–{profile.max_take_seconds}"
                        raise ReelError(f"A Long needs a WAV of {limits} seconds.")
                    raise ReelError(
                        f"A Short needs a nonempty WAV of at most {profile.max_take_seconds} seconds."
                    )
                audio.setpos(frames - 1)
                if len(audio.readframes(1)) != 2:
                    raise ReelError("Truncated WAV recording.")
            stream.seek(0)
            return file_digest(stream, "sha256").hexdigest()
    except (EOFError, wave.Error):
        raise ReelError("Invalid PCM WAV recording.") from None


def read_receipt(receipt: Path) -> str | None:
    try:
        with regular_file(receipt) as stream:
            recorded = stream.read(65)
    except FileNotFoundError:
        return None
    except (OSError, ReelError):
        raise ReelError(RECOVERY_ERROR) from None
    if not DIGEST.fullmatch(recorded):
        raise ReelError(RECOVERY_ERROR)
    return recorded.decode("ascii")


def reuse_wav(wav: Path, digest: str, profile: VideoFormat) -> bool:
    try:
        if wav_digest(wav, profile) == digest:
            return True
    except FileNotFoundError:
        return False  # Only an unoccupied name can be recovered from a pending take.
    except (OSError, ReelError):
        pass
    raise ReelError(RECOVERY_ERROR)


def pending_digest(pending: Path, receipt_digest: str | None, profile: VideoFormat) -> str | None:
    if pending.is_symlink():
        raise ReelError(RECOVERY_ERROR)
    if not pending.exists() and receipt_digest is None:
        return None
    digest = read_receipt(pending / "sha256")
    if (
        digest is None
        or (receipt_digest is not None and receipt_digest != digest)
        or not reuse_wav(pending / "take.wav", digest, profile)
    ):
        raise ReelError(RECOVERY_ERROR)
    return digest


def sync_directory(path: Path) -> None:
    fd = open_directory_nofollow(path, "Recording store directory")
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_take(pending: Path, target: Path, digest: str, profile: VideoFormat) -> None:
    wav = pending / "take.wav"
    try:
        os.link(wav, target)
    except FileExistsError:
        try:
            matches = wav_digest(target, profile) == digest
        except (OSError, ReelError):
            matches = False
        if not matches:
            raise ReelError("Existing digest-named WAV is invalid; not overwritten.") from None
    sync_directory(target.parent)
    wav.unlink()
    (pending / "sha256").unlink()
    pending.rmdir()


def record_take(root: Path, video: str, revision: str, voice_id: str, model_id: str) -> str:
    if not PROVIDER_ID.fullmatch(voice_id) or not PROVIDER_ID.fullmatch(model_id):
        raise ReelError("Voice and model IDs must contain only ASCII letters, digits, underscores or dashes.")
    script = approved_script(root, video, revision)
    recordings = Path(os.environ.get("REEL_RECORDINGS", ""))
    if not recordings.is_absolute() or not recordings.is_dir():
        raise ReelError("Set REEL_RECORDINGS to an existing absolute local recording directory.")
    recordings = recordings.resolve()
    cache = recordings / ".elevenlabs"
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.is_symlink():
        raise ReelError("The ElevenLabs cache must not use a symbolic link.")
    identity_fields = [revision, script.digest, script.profile.name, voice_id, model_id, OUTPUT_FORMAT]
    identity = sha256(json.dumps(identity_fields).encode()).hexdigest()
    receipt = cache / f"{identity}.sha256"
    pending = cache / f"{identity}.pending"

    def verify_approval() -> None:
        if approved_script(root, video, revision) != script:
            raise ReelError("The approved G2 script or video format changed; no recording was published.")

    # Keep the lock file in place: deleting it would let another caller lock a different inode.
    with regular_file(cache / f"{identity}.lock", os.O_CREAT | os.O_RDWR) as lock:
        flock(lock.fileno(), LOCK_EX)
        recorded = read_receipt(receipt)
        if recorded is not None and reuse_wav(recordings / f"{recorded}.wav", recorded, script.profile):
            verify_approval()
            return recorded
        digest = pending_digest(pending, recorded, script.profile)
        if digest is None:
            ffmpeg = which("ffmpeg")
            if ffmpeg is None:
                raise ReelError("Install FFmpeg before requesting an ElevenLabs take.")
            with TemporaryDirectory(prefix=".elevenlabs-", dir=cache) as temporary:
                directory = Path(temporary)
                verify_approval()
                download_speech(script.narration, voice_id, model_id, directory / "speech.mp3")
                normalize_take(ffmpeg, directory, script.profile)
                wav = directory / "take.wav"
                digest = wav_digest(wav, script.profile)
                verify_approval()
                # Install the verified WAV and its digest together before committing the public receipt.
                candidate = directory / "verified"
                candidate.mkdir()
                with wav.open("r+b") as stream:
                    os.fsync(stream.fileno())
                wav.rename(candidate / "take.wav")
                write_atomically(candidate / "sha256", digest.encode("ascii"))
                sync_directory(candidate)
                candidate.rename(pending)
        if recorded is None:
            sync_directory(cache)  # The pending pair must survive before the separate receipt can.
            write_atomically(receipt, digest.encode("ascii"))
        sync_directory(cache)
        verify_approval()
        publish_take(pending, recordings / f"{digest}.wav", digest, script.profile)
        return digest


@click.command(help="Record the approved science-shorts G2 narration with ElevenLabs (may incur charges).")
@click.argument("video")
@click.option("--revision", required=True, help="Exact approved G2 revision.")
@click.option("--voice-id", required=True, help="ElevenLabs voice ID.")
@click.option("--model-id", required=True, help="ElevenLabs TTS model ID.")
def main(video: str, revision: str, voice_id: str, model_id: str) -> None:
    try:
        require_outside_stage("Cannot request an ElevenLabs take")
        root = find_channel()
        if root != Path.cwd():
            raise ReelError("Run this command from the channel root.")
        digest = record_take(root, video, revision, voice_id, model_id)
    except ReelError as error:
        raise click.ClickException(str(error)) from None
    except OSError:
        raise click.ClickException("Cannot access channel or recording files; no automatic retry.") from None
    click.echo(f"recording_sha256: {digest}")


if __name__ == "__main__":
    main()
