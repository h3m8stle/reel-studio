"""Render a short, owner-timed B3 action study, not a final video."""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import wave
from hashlib import file_digest, sha256
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import Literal, TypedDict
from unicodedata import category

FPS = 30
SCENE_ID = "scene-001"
CLIP = "preview.mp4"
CANVAS_VERSION = "0.1.100"
B3_REVISION = "fe587eb7ffb79d36af65e1d264fb1878eefe3f0a"
# The sole bundled renderer before caption support (d6f926f).
LEGACY_PREVIEW_SHA256 = "1f1473054e8d607bdb61ae0ed296f5c6a8bf58f80f21346093c2017a7553e77e"


def run(*args: str, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(list(args), cwd=cwd, check=False, shell=False, capture_output=True)
    if result.returncode:
        detail = result.stderr[-800:].decode(errors="replace").strip()
        raise ValueError(f"{args[0]} exited with status {result.returncode}: {detail}")
    return result


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def frame_at_or_after(ms: int) -> int:
    return (ms * FPS + 999) // 1000


class CaptionCue(TypedDict):
    start_ms: int
    end_ms: int
    text: str
    on: int
    off: int


def caption_cues(value: object, duration_ms: int, *, canonical: bool = False) -> list[CaptionCue]:
    if not isinstance(value, list):
        raise ValueError("Expected caption_cues to be a list.")
    fields = {"start_ms", "end_ms", "text"}
    if canonical:
        fields.update(("on", "off"))
    cues: list[CaptionCue] = []
    for index, cue in enumerate(value):
        label = f"caption_cues[{index}]"
        if not isinstance(cue, dict) or cue.keys() != fields:
            raise ValueError(f"{label}: expected fields {', '.join(sorted(fields))}.")
        start, end, text = cue["start_ms"], cue["end_ms"], cue["text"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= duration_ms:
            raise ValueError(f"{label}: expected integer times with 0 <= start_ms < end_ms inside the scene.")
        if cues and start < cues[-1]["start_ms"]:
            raise ValueError(f"{label}: cues must be ordered by start_ms.")
        if cues and start < cues[-1]["end_ms"]:
            raise ValueError(f"{label}: cues must not overlap.")
        on, off = frame_at_or_after(start), frame_at_or_after(end)
        if on == off:
            raise ValueError(f"{label}: cue has no visible frame.")
        if canonical and (
            type(cue["on"]) is not int or type(cue["off"]) is not int or (cue["on"], cue["off"]) != (on, off)
        ):
            raise ValueError(f"{label}: incorrect ms-to-frame mapping.")
        if (
            not isinstance(text, str)
            or text.count("\n") > 1
            or not all(line.strip() for line in text.split("\n"))
            or any(category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in text if char != "\n")
        ):
            raise ValueError(
                f"{label}: expected one or two nonempty caption lines without control characters."
            )
        cues.append(CaptionCue(start_ms=start, end_ms=end, text=text, on=on, off=off))
    return cues


def _require_recording_bounds(samples: int, rate: int, *, short: bool = False) -> None:
    minimum, maximum = (12, 60) if short else (2, 10)
    if not (8000 <= rate <= 48000 and minimum * rate <= samples <= maximum * rate):
        raise ValueError(f"Expected a {minimum}–{maximum} second PCM WAV at 8–48 kHz.")


def recording_clock(samples: int, rate: int) -> tuple[int, int]:
    return (samples * FPS + rate - 1) // rate, samples * 1000 // rate


def recording(digest: str, directory: Path, *, short: bool = False) -> tuple[int, int]:
    """Stage the pinned recording as voice.wav and return its sample count and rate."""
    root = Path(os.environ.get("REEL_RECORDINGS", ""))
    if not root.is_absolute() or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Set absolute REEL_RECORDINGS and a lowercase recording_sha256.")
    limit_mb = 12 if short else 5
    limit_bytes = limit_mb * 1_000_000
    source = root / f"{digest}.wav"
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Expected a regular recording.")
        data = stream.read(limit_bytes + 1)
    if len(data) > limit_bytes or sha256(data).hexdigest() != digest:
        raise ValueError(f"Recording exceeds {limit_mb} MB or SHA-256 mismatch.")
    take = directory / "voice.wav"
    take.write_bytes(data)
    with wave.open(str(take)) as wav:
        rate, samples = int(wav.getframerate()), int(wav.getnframes())
        _require_recording_bounds(samples, rate, short=short)
        if wav.getnchannels() not in (1, 2) or wav.getsampwidth() != 2:
            raise ValueError("Expected mono or stereo 16-bit PCM.")
        if len(wav.readframes(samples)) != samples * 2 * wav.getnchannels():
            raise ValueError("Truncated WAV.")
    return samples, rate


def draw(
    directory: Path,
    frames: int,
    contact: int,
    captions: list[CaptionCue],
    runtime_identity: str | None,
    scene_id: str,
    action: Literal["on", "off"] = "on",
) -> tuple[subprocess.CompletedProcess[bytes], dict[str, str]]:
    """Draw numbered PNG frames and return the Node result and caption font identity."""
    from media_tools import executable
    from runtime_identity import canvas_installation, caption_font

    pack = Path(__file__).parent
    (directory / "caption-cues.json").write_text(json.dumps(captions, ensure_ascii=False), encoding="utf-8")
    canvas, version = canvas_installation(pack)
    if version != CANVAS_VERSION:
        raise ValueError(f"Use @napi-rs/canvas {CANVAS_VERSION}. See the pack README.")
    font_args: list[str] = []
    font_identity: dict[str, str] = {}
    if captions:
        font = caption_font(pack)
        if font is None:
            raise ValueError("Set REEL_B3_FONT to a Vietnamese .ttf or .otf; no default font found.")
        staged_font = directory / f"caption-font{font.suffix.lower()}"
        shutil.copyfile(font, staged_font)
        digest_font = sha256_file(staged_font)
        expected = json.loads(runtime_identity or "{}")
        if expected.get("caption_font") != [font.name, digest_font]:
            raise ValueError("Caption font changed since fingerprinting. Retry with a stable font.")
        font_args = [str(staged_font), f"Reel B3 {digest_font}"]
        font_identity = {"caption_font": font.name, "caption_font_sha256": digest_font}

    action_args: list[str] = []
    if action != "on":
        # Keep the two optional font argument positions even without captions.
        action_args = [action] if font_args else ["", "", action]
    runtime = run(
        executable("node"),
        "draw.mjs",
        "--",
        str(directory),
        str(frames),
        str(contact),
        str(canvas),
        scene_id,
        *font_args,
        *action_args,
        cwd=pack,
    )
    return runtime, font_identity


def preview() -> None:
    # Capture the harness pin before loading the channel's copy of the runtime helpers.
    runtime_identity = os.environ.get("REEL_RUNTIME_IDENTITY")
    from action_review import RenderedScene, review_action
    from media_tools import executable

    try:
        brief = json.loads(Path(os.environ["REEL_BRIEF"]).read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError("Expected a JSON brief with recording_sha256 and press_ms.") from error
    if not isinstance(brief, dict) or brief.keys() - {"caption_cues"} != {"recording_sha256", "press_ms"}:
        raise ValueError("Expected recording_sha256, press_ms and optional caption_cues in the JSON brief.")
    staging = Path(os.environ["REEL_STAGING"])
    pack = Path(__file__).parent
    with TemporaryDirectory(dir=staging) as scratch:
        directory = Path(scratch)
        digest, press_ms = brief["recording_sha256"], brief["press_ms"]
        samples, rate = recording(digest, directory)
        frames, duration_ms = recording_clock(samples, rate)
        if type(press_ms) is not int or not 500 <= press_ms <= duration_ms - 500:
            raise ValueError("Leave at least half a second before and after press_ms.")
        contact = frame_at_or_after(press_ms)
        captions = caption_cues(brief.get("caption_cues", []), duration_ms)
        sources = {
            name: sha256_file(pack / name)
            for name in (
                "preview.py",
                "runtime_identity.py",
                "media_tools.py",
                "draw.mjs",
                "b3-graphics.mjs",
                "action_review.py",
            )
        }
        ffmpeg = executable("ffmpeg")
        ffmpeg_version = run(ffmpeg, "-version", cwd=directory).stdout.decode(errors="replace").splitlines()
        runtime, font_identity = draw(directory, frames, contact, captions, runtime_identity, SCENE_ID)
        run(
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-framerate",
            str(FPS),
            "-i",
            "%03d.png",
            "-i",
            "voice.wav",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-metadata",
            f"comment=reel-b3:{digest}:{samples}:{rate}",
            CLIP,
            cwd=directory,
        )
        bundle = staging / "clip"
        bundle.mkdir()
        clip = (directory / CLIP).replace(bundle / CLIP)
        clip_sha256 = sha256_file(clip)
        handoff = {
            "schema_version": 1,
            "fps": FPS,
            "scene": {
                "id": SCENE_ID,
                "start_frame": 0,
                "end_frame": frames,
                "contact_frame": contact,
                "clip": CLIP,
                "clip_sha256": clip_sha256,
            },
            "inputs": {"recording_sha256": digest, "press_ms": press_ms, "duration_ms": duration_ms},
            "caption_cues": captions,
            "build": {
                "b3_revision": B3_REVISION,
                "renderer_files": sources,
                "runtime": {**json.loads(runtime.stdout), "canvas": CANVAS_VERSION, **font_identity},
                "ffmpeg": ffmpeg_version[0],
                "python": platform.python_version(),
            },
        }
        metadata = json.dumps(handoff, indent=2, sort_keys=True, ensure_ascii=False)
        (bundle / "scene.json").write_text(metadata + "\n", encoding="utf-8")
        review_action(
            RenderedScene(clip, clip_sha256, SCENE_ID, FPS, frames, contact),
            directory / "action-plan.json",
            staging / "action-evidence",
            ffmpeg,
        )


def verify_preview(bundle: Path) -> None:
    from media_tools import executable

    try:
        handoff = json.loads((bundle / "scene.json").read_bytes())
        scene = handoff["scene"]
        frames = scene["end_frame"]
        inputs = handoff["inputs"]
        cue = inputs["press_ms"]
        renderer = handoff["build"]["renderer_files"]["preview.py"]
        valid_timing = (
            handoff["schema_version"] == 1
            and handoff["fps"] == FPS
            and scene["id"] == SCENE_ID
            and scene["clip"] == CLIP
            and scene["start_frame"] == 0
            and type(frames) is int
            and 2 * FPS <= frames <= 10 * FPS
            and type(cue) is int
            and 0 < scene["contact_frame"] == frame_at_or_after(cue) < frames
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid B3 scene metadata.") from error
    if not valid_timing:
        raise ValueError("Invalid B3 scene timing.")
    probe = run(
        executable("ffprobe"),
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-count_frames",
        "-show_entries",
        "stream:format_tags=comment",
        "-of",
        "json",
        CLIP,
        cwd=bundle,
    )
    if probe.stderr:
        detail = probe.stderr[-800:].decode(errors="replace").strip()
        raise ValueError(f"ffprobe reported a decode error: {detail}")
    try:
        info = json.loads(probe.stdout)
        video, audio = info["streams"]
        pin = info["format"].get("tags", {}).get("comment")
        picture_start = float(video["start_time"])
        sound_start = float(audio["start_time"])
        valid = (
            (video["codec_type"], video["codec_name"]) == ("video", "h264")
            and (video["width"], video["height"], video["avg_frame_rate"]) == (540, 960, f"{FPS}/1")
            and int(video["nb_read_frames"]) == frames
            and abs(float(video["duration"]) - frames / FPS) <= 1 / FPS
            and (audio["codec_type"], audio["codec_name"]) == ("audio", "aac")
            and int(audio["nb_read_frames"]) > 0
            and abs(float(audio["duration"]) - frames / FPS) <= 0.06
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Expected one picture and one sound stream from ffprobe.") from error
    if not (
        abs(picture_start) <= 1 / FPS
        and abs(sound_start) <= 1 / FPS
        and abs(picture_start - sound_start) <= 1 / FPS
    ):
        raise ValueError("Stream presentation start is more than one frame out of sync.")
    if not valid:
        raise ValueError("Encoded preview does not match the recording timeline.")
    if scene.get("clip_sha256") != sha256_file(bundle / CLIP):
        raise ValueError("Encoded preview does not match the SHA-256 in scene.json.")
    if (
        renderer == LEGACY_PREVIEW_SHA256
        and pin is None
        and "caption_cues" not in handoff
        and "duration_ms" not in inputs
    ):
        return
    # Rechecks are cached by bundle hash. Use the exact WAV clock embedded at
    # encode time, not a mutable external file or the padded AAC duration.
    clock = re.fullmatch(r"reel-b3:([0-9a-f]{64}):([0-9]{1,6}):([0-9]{1,5})", pin or "")
    if clock is None or clock[1] != inputs.get("recording_sha256"):
        raise ValueError("Invalid B3 recording pin.")
    samples, rate = int(clock[2]), int(clock[3])
    _require_recording_bounds(samples, rate)
    expected_frames, duration_ms = recording_clock(samples, rate)
    if (
        type(inputs.get("duration_ms")) is not int
        or inputs["duration_ms"] != duration_ms
        or frames != expected_frames
    ):
        raise ValueError("Invalid B3 recording duration.")
    caption_cues(handoff.get("caption_cues"), duration_ms, canonical=True)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["check"]:
            verify_preview(Path(os.environ["REEL_ARTIFACT"]))
        else:
            preview()
    except (ValueError, OSError, wave.Error, EOFError) as error:
        raise SystemExit(f"B3 preview failed: {error}") from error
