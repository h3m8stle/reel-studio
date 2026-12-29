"""Turn one owner-timed recording into style samples, scene clips and a reviewed Short."""

import json
import os
import shutil
import sys
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from preview import (
    FPS,
    CaptionCue,
    caption_cues,
    draw,
    frame_at_or_after,
    recording,
    recording_clock,
    run,
    sha256_file,
)
from pydantic import BaseModel, ConfigDict, Field

from reel.channel import Name, Sha256Hex
from reel.foreach import unique_object
from reel.video_evidence import VisualCheck, extract_evidence, timestamp


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Scene(Model):
    id: Name
    end_ms: int
    press_ms: int
    action: Literal["on", "off"]


class Script(Model):
    recording_sha256: Sha256Hex
    difficult_scene: Name
    scenes: list[Scene] = Field(min_length=2, max_length=26)
    caption_cues: list[dict[str, object]]


class Drawing(Model):
    start_frame: int
    end_frame: int
    contact_frame: int
    press_ms: int
    action: Literal["on", "off"]
    captions: list[CaptionCue]
    sample: Literal["hook", "difficult"] | None
    sample_sha256: Sha256Hex | None = None

    @property
    def frames(self) -> int:
        return self.end_frame - self.start_frame


class Shot(Model):
    id: Name
    data: Drawing


def read_script(path: Path) -> Script:
    return Script.model_validate(json.loads(path.read_bytes(), object_pairs_hook=unique_object))


def plan(script: Script, samples: int, rate: int) -> list[Shot]:
    frames, duration = recording_clock(samples, rate)
    if not 10_000 <= script.scenes[0].end_ms <= 20_000:
        raise ValueError("The opening hook must last 10–20 seconds.")
    ids = [scene.id for scene in script.scenes]
    if len(set(ids)) != len(ids) or script.difficult_scene not in ids[1:]:
        raise ValueError("Use distinct scene IDs and select a difficult_scene after the hook.")
    if script.scenes[-1].end_ms != duration:
        raise ValueError("The last scene must end at the recording duration in whole milliseconds.")
    cues = caption_cues(script.caption_cues, duration)
    shots: list[Shot] = []
    start_ms = start_frame = cue_index = 0
    for scene in script.scenes:
        if scene.end_ms - start_ms < 2000 or not start_ms + 500 <= scene.press_ms <= scene.end_ms - 500:
            raise ValueError(f"{scene.id}: allow two seconds and leave 500 ms on each side of press_ms.")
        end_frame = frames if scene.id == ids[-1] else frame_at_or_after(scene.end_ms)
        captions: list[CaptionCue] = []
        while cue_index < len(cues) and cues[cue_index]["start_ms"] < scene.end_ms:
            cue = cues[cue_index]
            if cue["end_ms"] > scene.end_ms:
                raise ValueError(f"caption_cues[{cue_index}] crosses the end of scene {scene.id}.")
            # Round once on the recording clock, then translate to the clip's local frame zero.
            captions.append({**cue, "on": cue["on"] - start_frame, "off": cue["off"] - start_frame})
            cue_index += 1
        if not captions:
            raise ValueError(f"Scene {scene.id} needs at least one caption cue.")
        drawing = Drawing(
            start_frame=start_frame,
            end_frame=end_frame,
            contact_frame=frame_at_or_after(scene.press_ms),
            press_ms=scene.press_ms,
            action=scene.action,
            captions=captions,
            sample="hook" if not shots else "difficult" if scene.id == script.difficult_scene else None,
        )
        shots.append(Shot(id=scene.id, data=drawing))
        start_ms, start_frame = scene.end_ms, end_frame
    return shots


def encode(shot: Shot, output: Path, rate: int | None = None) -> None:
    from media_tools import executable

    drawing = shot.data

    with TemporaryDirectory(dir=output.parent) as scratch:
        directory = Path(scratch)
        draw(
            directory,
            drawing.frames,
            drawing.contact_frame - drawing.start_frame,
            drawing.captions,
            os.environ.get("REEL_RUNTIME_IDENTITY"),
            shot.id,
            drawing.action,
        )
        audio: list[str] = []
        if rate is not None:
            start = drawing.start_frame * rate // FPS
            end = drawing.end_frame * rate // FPS
            audio = [
                "-i",
                "../voice.wav",
                "-af",
                f"atrim=start_sample={start}:end_sample={end},asetpts=PTS-STARTPTS",
                "-c:a",
                "aac",
            ]
        run(
            executable("ffmpeg"),
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-framerate",
            str(FPS),
            "-i",
            "%03d.png",
            *audio,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            str(FPS),
            "out.mp4",
            cwd=directory,
        )
        (directory / "out.mp4").replace(output)


def style(script: Script, staging: Path) -> None:
    # Project the installed probe's pre-render pin onto the tools used by final.
    runtime = json.loads(os.environ["REEL_RUNTIME_IDENTITY"])
    tools = {name: runtime[name] for name in ("ffmpeg", "ffprobe")}
    (staging / "assembly-tools.json").write_text(json.dumps(tools), encoding="utf-8")
    samples, rate = recording(script.recording_sha256, staging, short=True)
    shots = plan(script, samples, rate)
    for shot in shots:
        if shot.data.sample:
            output = staging / f"{shot.data.sample}.mp4"
            encode(shot, output, rate)
            shot.data.sample_sha256 = sha256_file(output)
    (staging / "scenes.json").write_text(
        json.dumps([shot.model_dump() for shot in shots], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def prepare(script: Script, inputs: dict[str, Path], staging: Path) -> None:
    if sha256_file(inputs["voice"]) != script.recording_sha256:
        raise ValueError("The recording does not match G2.")
    with wave.open(str(inputs["voice"])) as wav:
        shots = plan(script, wav.getnframes(), wav.getframerate())
    for shot in shots:
        if shot.data.sample:
            shot.data.sample_sha256 = sha256_file(inputs[shot.data.sample])
    if json.loads(inputs["storyboard"].read_bytes()) != [shot.model_dump() for shot in shots]:
        raise ValueError("Style samples or scene timing no longer match the approved storyboard.")
    remaining = [shot.model_dump() for shot in shots if not shot.data.sample]
    (staging / "scenes.json").write_text(json.dumps(remaining, ensure_ascii=False), encoding="utf-8")


def copy_sample(source: Path, directory: Path, name: str) -> None:
    """Reuse approved pictures without splicing the preview's separately encoded audio."""
    from media_tools import executable

    shutil.copyfile(source, directory / "sample.mp4")
    run(
        executable("ffmpeg"),
        *"-nostdin -v error -xerror -protocol_whitelist file -f mov -i sample.mp4 -map 0:v:0".split(),
        "-c:v",
        "copy",
        "-video_track_timescale",
        str(FPS),
        name,
        cwd=directory,
    )


def verify_final(directory: Path, frames: int, recording_seconds: float) -> None:
    from media_tools import executable

    result = run(
        executable("ffprobe"),
        "-v",
        "error",
        "-show_frames",
        "-show_entries",
        "stream=codec_name,time_base,start_time,duration:frame=media_type,pts,width,height",
        "-of",
        "json",
        "final.mp4",
        cwd=directory,
    )
    probe = json.loads(result.stdout)
    picture, sound = probe["streams"]
    decoded = [frame for frame in probe["frames"] if frame["media_type"] == "video"]
    if (
        result.stderr
        or picture["codec_name"] != "h264"
        or picture["time_base"] != f"1/{FPS}"
        or len(decoded) != frames
        or any(
            (frame["pts"], frame["width"], frame["height"]) != (i, 540, 960)
            for i, frame in enumerate(decoded)
        )
        or sound["codec_name"] != "aac"
        or abs(float(sound["start_time"])) > 1 / FPS
        # MP4 presentation duration excludes AAC packet padding. Compare it to
        # the original PCM clock, not to the rounded-up final video frame.
        or abs(float(sound["duration"]) - recording_seconds) > 1 / FPS
    ):
        raise ValueError("Expected continuous 540×960 pictures and one aligned AAC recording.")


def assemble(script: Script, inputs: dict[str, Path], staging: Path) -> None:
    from media_tools import executable, version

    # The reviewer can raise even a cosmetic defect to blocking severity.
    if os.environ.get("REEL_REVIEW_DEFECTS"):
        raise ValueError("Automatic repair is disabled. Reject G3 and correct the Short inputs.")
    tools = json.loads(inputs["assembly-tools"].read_bytes())
    if tools != {name: version(name) for name in ("ffmpeg", "ffprobe")}:
        raise ValueError("Assembly tools changed after style. Retry with a stable FFmpeg installation.")
    manifest = Path(json.loads(os.environ["REEL_COLLECTIONS"])["clip"])
    members = json.loads(manifest.read_bytes())["items"]
    with TemporaryDirectory(dir=staging) as scratch:
        directory = Path(scratch)
        voice = directory / "voice.wav"
        shutil.copyfile(inputs["voice"], voice)
        if sha256_file(voice) != script.recording_sha256:
            raise ValueError("The recording does not match G2.")
        with wave.open(str(voice)) as wav:
            samples, rate = wav.getnframes(), wav.getframerate()
        shots = plan(script, samples, rate)
        remaining = [shot for shot in shots if not shot.data.sample]
        if json.loads(inputs["scenes"].read_bytes()) != [shot.model_dump() for shot in remaining]:
            raise ValueError("Scene timing differs from G2.")
        if [member["id"] for member in members] != [shot.id for shot in remaining]:
            raise ValueError("Clip order differs from G2.")
        clips = iter(members)
        playlist = ["ffconcat version 1.0"]
        for i, shot in enumerate(shots):
            if shot.data.sample:
                copy_sample(inputs[shot.data.sample], directory, f"{i}.mp4")
            else:
                shutil.copyfile(next(clips)["path"], directory / f"{i}.mp4")
            playlist.extend([f"file {i}.mp4", f"duration {shot.data.frames / FPS:.9f}"])
        (directory / "clips.ffconcat").write_text("\n".join(playlist) + "\n", encoding="ascii")
        run(
            executable("ffmpeg"),
            *"-nostdin -v error -xerror -protocol_whitelist file -f concat -safe 1 -i clips.ffconcat".split(),
            *"-i voice.wav -map 0:v:0 -map 1:a:0 -c:v copy -video_track_timescale".split(),
            str(FPS),
            *"-c:a aac -b:a 192k -movflags +faststart final.mp4".split(),
            cwd=directory,
        )
        verify_final(directory, shots[-1].data.end_frame, samples / rate)
        (directory / "final.mp4").replace(staging / "final.mp4")


def extract(script: Script, final: Path, staging: Path) -> None:
    def srt(ms: int) -> str:
        return "00:" + timestamp(ms).replace(".", ",")

    cues = caption_cues(script.caption_cues, script.scenes[-1].end_ms)
    with TemporaryDirectory(dir=staging) as scratch:
        narration = Path(scratch) / "narration.json"
        subtitles = Path(scratch) / "subtitles.srt"
        narration.write_text(json.dumps(script.caption_cues, ensure_ascii=False), encoding="utf-8")
        subtitles.write_text(
            "".join(
                f"{i}\n{srt(cue['start_ms'])} --> {srt(cue['end_ms'])}\n{cue['text']}\n\n"
                for i, cue in enumerate(cues, 1)
            ),
            encoding="utf-8",
        )
        checks = []
        start_ms = 0
        for scene in script.scenes:
            for phase, begin, end, lit in (
                ("before", start_ms, scene.press_ms, scene.action == "off"),
                ("after", scene.press_ms, scene.end_ms, scene.action == "on"),
            ):
                checks.append(
                    VisualCheck(
                        id=f"{scene.id}-{phase}",
                        scene=scene.id,
                        start_ms=begin,
                        end_ms=end,
                        intended=f"The lamp is {'lit' if lit else 'dark'} {phase} the switch press.",
                        reference=f"G2: {scene.action} at {scene.press_ms} ms. Inspect the lamp itself.",
                    )
                )
            start_ms = scene.end_ms
        claims = Path(scratch) / "claims.json"
        claims.write_text(json.dumps([check.model_dump() for check in checks]), encoding="utf-8")
        extract_evidence(final, narration, subtitles, staging / "evidence", visual_checks=claims)


def main(stage: str) -> None:
    inputs = {name: Path(path) for name, path in json.loads(os.environ["REEL_INPUTS"]).items()}
    staging = Path(os.environ["REEL_STAGING"])
    if stage == "script":
        script = read_script(inputs["brief"])
        with TemporaryDirectory(dir=staging) as scratch:
            plan(script, *recording(script.recording_sha256, Path(scratch), short=True))
        (staging / "script.json").write_text(script.model_dump_json(indent=2) + "\n", encoding="utf-8")
    elif stage == "style":
        style(read_script(inputs["script"]), staging)
    elif stage == "prepare":
        prepare(read_script(inputs["script"]), inputs, staging)
    elif stage == "render":
        shot = Shot.model_validate_json(Path(os.environ["REEL_ITEM"]).read_bytes())
        encode(shot, staging / "clip.mp4")
    elif stage == "final":
        assemble(read_script(inputs["script"]), inputs, staging)
    elif stage == "extract":
        extract(read_script(inputs["script"]), inputs["final"], staging)
    else:
        raise ValueError(f"Unknown Short stage: {stage}")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (OSError, ValueError, wave.Error, EOFError) as error:
        sys.exit(f"B3 Short failed: {error}")
