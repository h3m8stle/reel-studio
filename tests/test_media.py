import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import start_video

from reel.cli import main


def configure_media(channel):
    manifest = channel / "packs/demo/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    stages = pack["pipelines"]["text"]["stages"]
    stages.append(
        {
            "id": "voice",
            "executor": "command",
            "command": ["sh", "-c", 'printf "%s" "${TEST_VOICE:-original}" > "$REEL_STAGING/voice[1].wav"'],
            "needs": ["script"],
            "produces": {"voice": {"path": "voice[1].wav", "media": True}},
            "gate": "voice-review",
        },
    )
    stages.append(
        {
            "id": "finish",
            "executor": "command",
            "command": ["sh", "-c", 'echo final > "$REEL_STAGING/final.mp4"'],
            "needs": ["voice"],
            "produces": {"final": {"path": "final.mp4", "media": True}},
            "gate": "final-review",
        },
    )
    manifest.write_text(yaml.safe_dump(pack))
    return manifest


def invoke(runner, *args):
    result = runner.invoke(main, args)
    assert result.exit_code == 0, result.output
    return result.output


def approve(runner, gate):
    listing = invoke(runner, "gate", "show", "rain", gate)
    revision = next(line.split(": ", 1)[1] for line in listing.splitlines() if line.startswith("Revision: "))
    invoke(runner, "approve", "rain", gate, revision)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("changed", [False, True])
def test_clone_recovers_approved_media(channel, tmp_path, monkeypatch, changed):
    configure_media(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    for gate in ("voice-review", "final-review"):
        invoke(runner, "tick", "rain")
        approve(runner, gate)

    voice = "videos/rain/artifacts/voice/voice[1].wav"
    script = "videos/rain/artifacts/write/script.md"
    git(channel, "add", "--all")
    tracked = git(channel, "ls-files").splitlines()
    assert voice not in tracked
    assert script in tracked
    assert "videos/rain/state.json" in tracked
    assert git(channel, "check-ignore", "--", voice).strip() == voice
    literal_neighbor = channel / "videos/rain/artifacts/voice/voice1.wav"
    literal_neighbor.touch()
    assert "voice1.wav" in git(channel, "status", "--short", "--untracked-files=all")
    git(
        channel, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit", "-m", "Save channel"
    )

    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--", str(channel), str(clone))
    assert not (clone / voice).exists()
    monkeypatch.chdir(clone)
    status = invoke(runner, "status", "rain")
    assert "voice-review (voice): missing" in status
    assert "Missing artifacts: artifacts/finish/final.mp4." in status
    if changed:
        monkeypatch.setenv("TEST_VOICE", "changed")
    output = invoke(runner, "tick", "rain")
    if changed:
        assert "Waiting for gate 'voice-review'" in output
        approve(runner, "voice-review")
        invoke(runner, "tick", "rain")
    else:
        assert "Waiting for gate" not in output
    assert (clone / voice).read_text() == ("changed" if changed else "original")
    assert "final-review (finish): approved" in invoke(runner, "status", "rain")
    assert (clone / script).read_bytes() == (channel / script).read_bytes()


def test_check_rejects_mixed_media_and_text_outputs(channel):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack["pipelines"]["text"]["stages"][1]["produces"]["notes"] = {"path": "notes.md"}
    manifest.write_text(yaml.safe_dump(pack))
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code != 0
    assert "must produce only media or only text" in result.output


@pytest.mark.parametrize(
    ("check", "fragment"),
    [
        ({"kind": "format", "format": "mp4"}, "expected mp4 content"),
        ({"kind": "aspect_ratio", "width": 16, "height": 9}, "display aspect ratio is 9:16"),
        ({"kind": "duration", "max_seconds": 59}, "exceeds 59"),
        ({"kind": "audio_present"}, "no audio stream"),
    ],
)
def test_builtin_media_check_blocks_promotion(channel, tmp_path, monkeypatch, check, fragment):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack["checks"] = {"media-check": {"artifact": "voice", "builtin": check}}
    manifest.write_text(yaml.safe_dump(pack))
    probe = tmp_path / "ffprobe"
    probe.write_text(
        "#!/bin/sh\n"
        'printf \'%s\' \'{"format":{"format_name":"mov,mp4,m4a,3gp,3g2,mj2",'
        '"duration":"60.000","tags":{"major_brand":"qt  "}},"streams":['
        '{"codec_type":"video","width":16,"height":9,"side_data_list":[{"rotation":90}]}]}\'\n',
        encoding="utf-8",
    )
    probe.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code != 0
    assert fragment in result.output
    assert not Path("videos/rain/artifacts/voice").exists()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are needed for the generated media fixture",
)
@pytest.mark.parametrize("suffix", ["mp4", "mov", "wav"])
def test_builtin_checks_verify_real_media(channel, tmp_path, suffix):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack_dir = manifest.parent
    sample = pack_dir / f"sample.{suffix}"
    inputs = ["-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono"]
    expected_format = "mp4" if suffix == "mov" else suffix
    checks = {"format": {"kind": "format", "format": expected_format}, "audio": {"kind": "audio_present"}}
    if suffix != "wav":
        inputs += ["-f", "lavfi", "-i", "color=s=32x18:r=10", "-c:v", "mpeg4"]
        checks["aspect"] = {"kind": "aspect_ratio", "width": 16, "height": 9}
    subprocess.run(["ffmpeg", "-v", "error", *inputs, "-t", "1", str(sample)], check=True)
    checks["duration"] = {"kind": "duration", "min_seconds": 1, "max_seconds": 1}
    stage = pack["pipelines"]["text"]["stages"][1]
    stage["command"] = ["sh", "-c", f'cp sample.{suffix} "$REEL_STAGING/voice[1].wav"']
    pack["checks"] = {name: {"artifact": "voice", "builtin": check} for name, check in checks.items()}
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    start_video(tmp_path, runner)
    if suffix == "mov":
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code != 0
        assert "expected mp4 content" in result.output
        assert not Path("videos/rain/artifacts/voice").exists()
    else:
        assert "Waiting for gate 'voice-review'" in invoke(runner, "tick", "rain")
        approve(runner, "voice-review")
