import json
import os
import re
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from test_final_speech import ffmpeg
from test_science_shorts import NARRATION, SCRIPT, WIDE, add_take
from test_short_scenes import (
    SceneAdapter,
    assert_invalid_plan_blocks_style,
    assert_rendered_style_captions,
    decode,
    install_changed_captions,
    invoke,
)
from test_video_review import defect

from reel.agents import AGENT_ADAPTERS


def approve_trial_gate(video, gate):
    shown = invoke("gate", "show", video.name, gate)
    assert f"{gate} ({'script' if gate == 'g2' else gate}): waiting" in shown
    if gate == "g2":
        assert "Cross-review: clear" in shown
    revision = shown.split("Revision: ")[1].splitlines()[0]
    invoke("approve", video.name, gate, revision)


@pytest.fixture
def long_video(tmp_path, monkeypatch, request):
    root = tmp_path / "trial"
    invoke("init", "--pack", "science-shorts", str(root))
    monkeypatch.chdir(root)
    positioning = (Path(__file__).resolve().parents[1] / "examples/demo-positioning.yaml").read_text()
    draft = positioning.replace("English", "Vietnamese").replace("[short]", "[short, long]")
    draft = draft.replace("YouTube Shorts", "YouTube").encode()
    (root / "g1/positioning.yaml").write_bytes(draft)
    invoke("g1", "approve", sha256(draft).hexdigest(), "--by", "Trial Owner")
    invoke("check")
    adapter = LongAdapter()
    narration = getattr(request, "param", NARRATION)
    adapter.script = SCRIPT.replace("A cold glass can collect water from the air.", narration)
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    brief = tmp_path / "brief.md"
    brief.write_text("Explain condensation on cold glass in three minutes.")
    invoke("new", "dew", "--pipeline", "science-shorts.long", "--brief", str(brief))
    video = root / "videos/dew"
    assert "Waiting for gate 'g2'" in invoke("tick", video.name)
    assert adapter.calls[-2:] == [("script", "gpt-6.2-sol"), ("review-script", "gpt-6.2-astra")]
    assert not (video / "artifacts/voice").exists()
    approve_trial_gate(video, "g2")
    monkeypatch.setenv("REEL_RECORDINGS", str(tmp_path))
    return video, adapter


def pin_test_recording(video, tmp_path, seconds):
    wav = tmp_path / "take.wav"
    ffmpeg(tmp_path, "-f", "lavfi", "-i", f"sine=f=440:d={seconds}:r=48000", wav.name)
    digest = sha256(wav.read_bytes()).hexdigest()
    take = wav.rename(tmp_path / f"{digest}.wav")
    pin_long_take(video, digest)
    return take


def pin_long_take(video, digest):
    (video / "video.yaml").write_text(
        f'pipeline: science-shorts.long\nparams:\n  recording_sha256: "{digest}"\n  art_direction: ""\n'
    )


@pytest.mark.parametrize("seconds", [149.99, 150, 209, 209.01])
def test_long_import_checks_pcm_before_planning(long_video, tmp_path, monkeypatch, seconds):
    video, _ = long_video
    monkeypatch.delenv("REEL_WHISPER_HOME", raising=False)
    pin_test_recording(video, tmp_path, seconds)
    failed = invoke("tick", video.name, success=False)
    voice = video / "artifacts/voice/voice.wav"
    if seconds in (150, 209):
        assert voice.is_file()
        assert "REEL_WHISPER_HOME" in failed
    else:
        assert "150" in failed
        assert "209" in failed
        assert not voice.exists()


def assert_voice_promoted(video, take):
    stopped = invoke("tick", video.name, success=False)
    assert "Stage 'plan' failed" in stopped
    assert "REEL_WHISPER_HOME" in stopped
    voice = video / "artifacts/voice/voice.wav"
    assert sha256(voice.read_bytes()).hexdigest() == take.stem
    assert "voice: complete" in invoke("status", video.name)


def approved_g2_revision(video):
    gate = invoke("gate", "show", video.name, "g2", "--no-content")
    assert "g2 (script): approved" in gate
    return gate.split("Revision: ")[1].splitlines()[0]


def test_long_and_short_isolate_voice_import_and_staleness(long_video, tmp_path, monkeypatch):
    long, _ = long_video
    short = long.with_name("cold-glass")
    brief = tmp_path / "short.md"
    brief.write_text("Why does a cold glass get wet on the outside?")
    invoke("new", short.name, "--pipeline", "science-shorts.short", "--brief", str(brief))
    assert "Waiting for gate 'g2'" in invoke("tick", short.name)
    approve_trial_gate(short, "g2")

    # Stop at planning after a successful import, before speech recognition.
    monkeypatch.delenv("REEL_WHISPER_HOME", raising=False)
    short_take = add_take(short, tmp_path)
    pin_long_take(long, short_take.stem)
    rejected = invoke("tick", long.name, success=False)
    assert "A Long needs a WAV of 150–209 seconds" in rejected
    assert not (long / "artifacts/voice/voice.wav").exists()

    assert_voice_promoted(short, short_take)
    long_take = pin_test_recording(long, tmp_path, 150)
    assert_voice_promoted(long, long_take)
    revisions = {video: approved_g2_revision(video) for video in (short, long)}

    profile = long.parents[1] / "packs/science-shorts/long_format.py"
    with profile.open("a") as stream:
        stream.write("\n# Revised Long profile\n")

    for video, expected in ((long, "stale"), (short, "complete")):
        status = invoke("status", video.name)
        assert "Cannot inspect" not in status
        assert f"voice: {expected}" in status
        assert approved_g2_revision(video) == revisions[video]


class LongAdapter(SceneAdapter):
    reviews = 0
    scaled_take = False

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        if not images or self.scaled_take:
            return super().run(model, prompt, work, log, lock_fd, images=images)
        assert model == "gpt-6.2-astra"
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        assert set(context["inputs"]) == {"brief", "evidence"}
        evidence = Path(context["inputs"]["evidence"])
        assert images == tuple(evidence / f"sheet-{i}.png" for i in range(1, 11))
        assert all(not image.stat().st_mode & 0o222 for image in images)
        index = json.loads((evidence / "index.json").read_bytes())
        assert index["frames"][-1] == {"time_ms": 178000, "sheet": 10, "tile": 9}
        assert index["narration"][-1]["end_ms"] > 170000
        assert index["subtitles"][1]["text"].startswith("Hơi")
        self.reviews += 1
        problem = defect(target="draw[scene-002]", location="tile:5:5", excerpt="01:20.000")
        problem.update(code="bad-frame", status="open" if self.reviews == 1 else "resolved")
        (work / "review.json").write_text(json.dumps({"defects": [problem]}))
        return 0


def speech_runtime(tmp_path, monkeypatch, narration=NARRATION):
    # Three long shots keep the real 5,400-frame encode while bounding process launches.
    words = [[word, 100 + i * 10000, 9000 + i * 10000] for i, word in enumerate(narration.split())]
    runtime = tmp_path / "runtime/bin/python"
    runtime.parent.mkdir(parents=True)
    runtime.write_text(
        f"""#!{sys.executable}
import array, json, sys, wave
words = {words!r}
if sys.argv[-1] == 'recognize.py':
    with wave.open(sys.stdin.buffer, 'rb') as stream:
        pcm = array.array('i', stream.readframes(stream.getframerate()))
    hz = sum(a < 0 <= b for a, b in zip(pcm, pcm[1:]))
    assert 420 < hz < 460 or 860 < hz < 900, hz
    if hz > 600:
        words[0][0] = 'Không'
    words = [[*row, 0.95] for row in words]
print(json.dumps(words))
"""
    )
    runtime.chmod(0o755)
    monkeypatch.setenv("REEL_WHISPER_HOME", str(tmp_path))


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires AppKit text measurements")
@pytest.mark.parametrize("long_video", [WIDE], indirect=True)
def test_wide_caption_fits_the_approved_landscape_card(long_video, tmp_path, monkeypatch):
    video, _ = long_video
    pin_test_recording(video, tmp_path, 180)
    speech_runtime(tmp_path, monkeypatch, WIDE)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    board = (video / "artifacts/style/hook.svg").read_text()
    assert WIDE.split()[0] in board
    width = re.search(r'textLength="([0-9.]+)"', board)
    assert width
    assert 700 < float(width[1]) <= 776


def mock_long_raster(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        raster = tmp_path / "osascript"
        raster.write_text(
            "#!/bin/sh\nset -e\n"
            'if [ "$4" = measure ]; then\n'
            """echo '{"hook":[40,[480,480]],"mechanism":[40,[480,480]],"payoff":[40,[480,480]]}'\n"""
            "exit 0\nfi\n"
            "color=$(grep -o '#[[:xdigit:]]\\{6\\}' scene.json | head -1)\n"
            'ffmpeg -v error -f lavfi -i "color=$color:s=1920x1080" -frames:v 1 -threads 1 off.png\n'
            "cp off.png on.png\n"
        )
        raster.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")


def test_long_stays_current_across_short_caption_updates(long_video, tmp_path, monkeypatch):
    video, _ = long_video
    pin_test_recording(video, tmp_path, 180)
    speech_runtime(tmp_path, monkeypatch)
    mock_long_raster(tmp_path, monkeypatch)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    before = invoke("status", video.name)
    install_changed_captions(tmp_path, monkeypatch)
    for name in (
        "short_captions.py",
        "science_shorts_runtime_identity.py",
        "short_render.py",
        "storyboard.py",
    ):
        with (video.parents[1] / "packs/science-shorts" / name).open("a") as script:
            script.write("\n# New Short implementation\n")
    assert invoke("status", video.name) == before


def test_long_invalid_plan_blocks_style(long_video, tmp_path, monkeypatch):
    video, adapter = long_video
    pin_test_recording(video, tmp_path, 180)
    speech_runtime(tmp_path, monkeypatch)
    mock_long_raster(tmp_path, monkeypatch)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert_invalid_plan_blocks_style(video)
    assert not adapter.drawn


def test_long_recovers_one_clip_then_repairs_one_drawing_before_g3(long_video, tmp_path, monkeypatch):
    video, adapter = long_video
    root = video.parents[1]
    artifacts = video / "artifacts"
    pin_test_recording(video, tmp_path, 180)
    speech_runtime(tmp_path, monkeypatch)
    mock_long_raster(tmp_path, monkeypatch)
    encoder = shutil.which("ffmpeg")
    wrapper = tmp_path / "ffmpeg"
    log = tmp_path / "encodes"
    wrapper.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
if sys.argv[-1] == 'clip.mp4':
    color = json.loads(Path('scene.json').read_bytes())['layers'][0][0]
    with Path({str(log)!r}).open('a') as stream: print(color, file=stream)
    if color == '#00ff00' and os.getenv('FAIL_SECOND'): sys.exit(1)
os.execv({encoder!r}, [{encoder!r}, *sys.argv[1:]])
"""
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert not adapter.drawn
    assert not (artifacts / "prepare-scenes").exists()
    board = (artifacts / "style/hook.svg").read_text()
    assert 'viewBox="0 0 1920 1080"' in board
    approve_trial_gate(video, "style")
    (root / "channel.yaml").write_text("max_retries: 0\n")
    with monkeypatch.context() as patch:
        patch.setenv("FAIL_SECOND", "1")
        assert "render[scene-002]" in invoke("tick", video.name, success=False)
        assert "retries exhausted" in invoke("tick", video.name, success=False)
    assert not (artifacts / "render/items/scene-002/clip.mp4").exists()
    assert not (artifacts / "final").exists()
    assert not adapter.reviews
    assert "Waiting for gate 'g3'" in invoke("tick", video.name, "--retry-item", "render[scene-002]")
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003", "scene-002"]
    assert log.read_text().splitlines() == ["#ff0000", "#00ff00", "#00ff00", "#0000ff", "#0088ff"]
    assert adapter.reviews == 2
    shown = invoke("gate", "show", video.name, "g3")
    assert "long-final:" in shown
    assert "Cross-review: clear" in shown
    assert_rendered_style_captions(artifacts)
    final = artifacts / "final/final.mp4"
    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(final)],
            cwd=tmp_path,
            shell=False,
        )
    )
    picture, audio = probe["streams"]
    assert (picture["width"], picture["height"], picture["nb_frames"]) == (1920, 1080, "5400")
    assert audio["codec_name"] == "aac"
    assert float(probe["format"]["duration"]) == pytest.approx(180, abs=0.05)
    if sys.platform == "darwin":
        pixels = decode(final, "-frames:v", "1", "-vf", "crop=2:2:500:540")
        assert pixels[0] > 230
        assert pixels[1] < 25
        caption = decode(final, "-vf", "select=eq(n\\,30),crop=800:220:1080:430", "-frames:v", "1")
        assert b"\xff\xff\xff" in caption
    evidence = artifacts / "extract/evidence"
    original = (evidence / "index.json").read_bytes()
    ffmpeg(
        tmp_path,
        "-i",
        str(final),
        "-f",
        "lavfi",
        "-i",
        "sine=f=880:d=180:r=48000",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "copy",
        "-af",
        "loudnorm=I=-12:TP=-2",
        "-ar",
        "48000",
        "-c:a",
        "aac",
        "changed.mp4",
    )
    (tmp_path / "changed.mp4").replace(final)
    failed = invoke("tick", video.name, success=False)
    assert "extract" in failed
    assert "G2 word 1" in failed
    assert (evidence / "index.json").read_bytes() == original
    assert adapter.reviews == 2


@pytest.mark.parametrize(
    ("seconds", "size", "failure"),
    [
        (149, "160x90", "below 150"),
        (150, "160x90", None),
        (210, "160x90", None),
        (211, "160x90", "exceeds 210"),
        (180, "90x160", "display aspect ratio"),
    ],
)
def test_long_checks_guard_staged_mp4(channel, tmp_path, seconds, size, failure):
    # Isolate pack checks from assembly's own decoded-frame and speech validation.
    invoke("pack", "add", "science-shorts")
    manifest = channel / "packs/science-shorts/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    stages = pack["pipelines"]["long"]["stages"]
    final = next(stage for stage in stages if stage["id"] == "final")
    stages[:] = [
        {
            "id": "final",
            "executor": "command",
            "command": [
                "sh",
                "-c",
                'ffmpeg -v error -f lavfi -i "$1" -f lavfi -i "$2" -af volume=9.5dB '
                '-c:v libx264 -c:a aac "$REEL_STAGING/final.mp4"',
                "--",
                f"color=s={size}:r=1:d={seconds}",
                f"sine=r=48000:d={seconds}",
            ],
            "produces": final["produces"],
        }
    ]
    manifest.write_text(yaml.safe_dump(pack))
    brief = tmp_path / "brief.md"
    brief.write_text("Check a staged Long.")
    invoke("new", "bounds", "--pipeline", "science-shorts.long", "--brief", str(brief))
    output = invoke("tick", "bounds", success=failure is None)
    promoted = channel / "videos/bounds/artifacts/final/final.mp4"
    if failure is not None:
        assert failure in output
        assert not promoted.exists()
    else:
        assert promoted.is_file()


@pytest.mark.parametrize(("pipeline", "frames", "size"), [("short", 182, "90x160"), ("long", 4502, "160x90")])
@pytest.mark.parametrize("missing_frames", [60, 2, 1])
def test_final_requires_picture_through_the_voice(channel, tmp_path, pipeline, frames, size, missing_frames):
    # Use the actual pack checks and G3 with a fast stand-in for the stage that muxes
    # the final: full-length, level-checked audio, but a shorter decoded picture.
    invoke("pack", "add", "science-shorts")
    manifest = channel / "packs/science-shorts/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    stages = pack["pipelines"][pipeline]["stages"]
    final = next(stage for stage in stages if stage["id"] == "final")
    stages[:] = [
        dict(
            id="final",
            executor="command",
            command=[
                "sh",
                "-c",
                'ffmpeg -v error -f lavfi -i "$1" -f lavfi -i "$2" '
                '-c:v libx264 -c:a aac -movie_timescale 1000 "$REEL_STAGING/final.mp4"',
                "--",
                f"color=s={size}:r=30:d={frames // 30 + 1},trim=end_frame={frames - missing_frames}",
                f"sine=r=48000:d={frames // 30 + 1},atrim=end_sample={frames * 1600},volume=9.5dB",
            ],
            gate=final["gate"],
            produces=final["produces"],
        )
    ]
    # Keep checks for the remaining graph, including the real final/G3 checks.
    artifacts = {
        artifact
        for definition in pack["pipelines"].values()
        for stage in definition["stages"]
        for artifact in stage["produces"]
    }
    pack["checks"] = {name: check for name, check in pack["checks"].items() if check["artifact"] in artifacts}
    manifest.write_text(yaml.safe_dump(pack))
    brief = tmp_path / "brief.md"
    brief.write_text(f"Check picture coverage for a staged {pipeline}.")
    invoke("new", "coverage", "--pipeline", f"science-shorts.{pipeline}", "--brief", str(brief))
    accepted = missing_frames == 1
    output = invoke("tick", "coverage", success=accepted)
    promoted = channel / "videos/coverage/artifacts/final/final.mp4"
    if accepted:
        assert "Waiting for gate 'g3'" in output
        assert promoted.is_file()
    else:
        assert "Picture coverage" in output
        assert not promoted.exists()
