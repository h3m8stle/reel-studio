import os
import shutil
import subprocess
from json import dumps
from pathlib import Path
from shlex import quote

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import approve_positioning, replacement_positioning, set_max_retries, start_video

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
            "command": [
                "sh",
                "-c",
                'if [ -n "$TEST_FINISH_LOG" ]; then echo ran >> "$TEST_FINISH_LOG"; fi\n'
                'echo final > "$REEL_STAGING/final.mp4"',
            ],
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


def install_probe(tmp_path, monkeypatch, metadata, *, diagnostic="", status=0):
    probe = tmp_path / "ffprobe"
    probe.write_text(
        f"#!/bin/sh\nprintf '%s' {quote(diagnostic)} >&2\n"
        f"printf '%s' {quote(dumps(metadata))}\nexit {status}\n",
        encoding="utf-8",
    )
    probe.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def clone_channel(channel, tmp_path, monkeypatch):
    git(
        channel, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit", "-m", "Save channel"
    )
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--", str(channel), str(clone))
    monkeypatch.chdir(clone)
    return clone


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("restore_final", [False, True])
def test_clone_recovers_approved_media(channel, tmp_path, monkeypatch, changed, restore_final):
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
    clone = clone_channel(channel, tmp_path, monkeypatch)
    assert not (clone / voice).exists()
    status = invoke(runner, "status", "rain")
    assert "voice-review (voice): missing" in status
    assert "Missing artifacts: artifacts/finish/final.mp4." in status
    if restore_final:
        final = Path("videos/rain/artifacts/finish/final.mp4")
        (clone / final).parent.mkdir(parents=True)
        shutil.copy2(channel / final, clone / final)
    finish_log = tmp_path / "finish.log"
    monkeypatch.setenv("TEST_FINISH_LOG", str(finish_log))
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
    assert finish_log.exists() == (changed or not restore_final)


def configure_preview(channel, *, diagnostic=True):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    stage = pack["pipelines"]["text"]["stages"][-1]
    evidence = {"path": "evidence", "media": True}
    if diagnostic:
        evidence["diagnostic"] = True
    stage["produces"]["report"] = evidence
    stage["command"][-1] = (
        'printf "%s" "${TEST_CLIP:-original}" > "$REEL_STAGING/final.mp4"\n'
        'if [ "$TEST_REPORT" != missing ]; then\n'
        '  mkdir "$REEL_STAGING/evidence"\n'
        '  printf "%s" "$TEST_REPORT" > "$REEL_STAGING/evidence/report.json"\n'
        "fi"
    )
    manifest.write_text(yaml.safe_dump(pack))


@pytest.mark.parametrize(
    ("diagnostic", "clip", "retained"),
    [(True, "original", True), (True, "changed", False), (False, "original", False)],
)
def test_tick_reviews_regenerated_clip_not_diagnostics(
    channel, tmp_path, monkeypatch, diagnostic, clip, retained
):
    configure_preview(channel, diagnostic=diagnostic)
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    approve(runner, "voice-review")
    monkeypatch.setenv("TEST_REPORT", "insufficient")
    invoke(runner, "tick", "rain")
    assert "artifacts/finish/evidence" in invoke(runner, "gate", "show", "rain")
    approve(runner, "final-review")
    report = channel / "videos/rain/artifacts/finish/evidence/report.json"
    shutil.rmtree(report.parent)
    assert "final-review (finish): missing" in invoke(runner, "status", "rain")
    monkeypatch.setenv("TEST_REPORT", "clear")
    monkeypatch.setenv("TEST_CLIP", clip)
    output = invoke(runner, "tick", "rain")
    assert report.read_text() == "clear"
    assert ("is complete" if retained else "Waiting for gate 'final-review'") in output
    if clip == "changed":
        # Restoring just the old clip must not bless the new clip's evidence.
        (report.parent.parent / "final.mp4").write_text("original")
        assert "Waiting for gate 'final-review'" in invoke(runner, "tick", "rain")
        assert "same promotion" in invoke(runner, "gate", "show", "rain")


def test_first_diagnostic_opt_in_reopens_legacy_approval(channel, tmp_path):
    configure_preview(channel, diagnostic=False)
    runner = CliRunner()
    start_video(tmp_path, runner)
    for gate in ("voice-review", "final-review"):
        invoke(runner, "tick", "rain")
        approve(runner, gate)
    assert "is complete" in invoke(runner, "tick", "rain")
    manifest = channel / "packs/demo/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["pipelines"]["text"]["stages"][-1]["produces"]["report"]["diagnostic"] = True
    manifest.write_text(yaml.safe_dump(pack))
    assert "Waiting for gate 'final-review'" in invoke(runner, "tick", "rain")
    approve(runner, "final-review")
    assert "is complete" in invoke(runner, "tick", "rain")


@pytest.mark.parametrize(
    ("clip", "new_producer", "tamper"),
    [
        ("original", False, False),
        ("original", True, False),
        ("changed", False, False),
        ("changed", True, False),
        ("original", True, True),
    ],
)
def test_checkout_recovers_only_the_approved_clip_with_new_evidence(
    channel, tmp_path, monkeypatch, clip, new_producer, tamper
):
    configure_preview(channel)
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    monkeypatch.setenv("TEST_REPORT", "insufficient")
    for gate in ("voice-review", "final-review"):
        invoke(runner, "tick", "rain")
        approve(runner, gate)
    git(channel, "add", "--all")
    clone = clone_channel(channel, tmp_path, monkeypatch)
    output = clone / "videos/rain/artifacts/finish"
    assert not output.exists()
    if new_producer:
        manifest = clone / "packs/demo/pack.yaml"
        pack = yaml.safe_load(manifest.read_text())
        pack["pipelines"]["text"]["stages"][-1]["command"][-1] += "\n# report generator v2"
        manifest.write_text(yaml.safe_dump(pack))
    monkeypatch.setenv("TEST_REPORT", "clear")
    monkeypatch.setenv("TEST_CLIP", clip)
    resumed = invoke(runner, "tick", "rain")
    assert ("is complete" if clip == "original" else "Waiting for gate 'final-review'") in resumed
    assert (output / "evidence/report.json").read_text() == "clear"

    # Archive the approval after a failed repair. Only the exact approved product
    # can recover the producer; the reopened gate still requires a new decision.
    media = output / "final.mp4"
    media.unlink()
    monkeypatch.setenv("TEST_REPORT", "missing")
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    revision = approve_positioning(clone, runner, replacement_positioning(clone))
    invoke(runner, "g1", "switch", "rain", revision, "--return-to", "final-review")
    media.write_text(clip)
    if tamper:
        (output / "evidence/report.json").write_text("unverified")
    restored = runner.invoke(main, ["tick", "rain"])
    if clip == "original" and not tamper:
        assert restored.exit_code == 0, restored.output
        assert "Waiting for gate 'final-review'" in restored.output
    else:
        assert restored.exit_code == 1, restored.output
        assert "retries exhausted" in restored.output


@pytest.mark.parametrize("artifact", ["final.mp4", "evidence/report.json"])
@pytest.mark.parametrize("approved", [False, True])
def test_mixed_promotion_requires_rejection_before_regeneration(
    channel, tmp_path, monkeypatch, artifact, approved
):
    configure_preview(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    approve(runner, "voice-review")
    invoke(runner, "tick", "rain")
    if approved:
        approve(runner, "final-review")
    output = channel / "videos/rain/artifacts/finish"
    (output / artifact).write_text("edited")
    listing = invoke(runner, "gate", "show", "rain")
    for inspection in (listing, invoke(runner, "status", "rain")):
        assert "final-review (finish): waiting" in inspection
        assert "same promotion" in inspection
        assert "report: " not in inspection
    revision = listing.split("Revision: ", 1)[1].splitlines()[0]
    result = runner.invoke(main, ["approve", "rain", "final-review", revision])
    assert result.exit_code == 1, result.output
    assert "nothing to approve" in result.output
    invoke(runner, "reject", "rain", "final-review", revision, "--note", "Regenerate the pair.")
    monkeypatch.setenv("TEST_REPORT", "regenerated")
    assert "Waiting for gate 'final-review'" in invoke(runner, "tick", "rain")
    assert (output / "final.mp4").read_text() == "original"
    assert (output / "evidence/report.json").read_text() == "regenerated"
    assert "artifacts/finish/evidence" in invoke(runner, "gate", "show", "rain")
    approve(runner, "final-review")
    assert "is complete" in invoke(runner, "tick", "rain")


@pytest.mark.parametrize("tamper", ["content", "mode", "missing"])
def test_diagnostic_integrity_is_required_even_after_approval(channel, tmp_path, monkeypatch, tamper):
    configure_preview(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    approve(runner, "voice-review")
    monkeypatch.setenv("TEST_REPORT", "clear")
    invoke(runner, "tick", "rain")
    approve(runner, "final-review")
    output = channel / "videos/rain/artifacts/finish"
    report = output / "evidence/report.json"
    if tamper == "missing":
        shutil.rmtree(report.parent)
        monkeypatch.setenv("TEST_REPORT", "missing")
        monkeypatch.setenv("TEST_CLIP", "replacement")
    elif tamper == "mode":
        report.chmod(0o755)
    else:
        report.write_text("edited")
    result = runner.invoke(main, ["tick", "rain"])
    if tamper == "missing":
        assert result.exit_code == 1, result.output
        assert "evidence" in result.output
    else:
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'final-review'" in result.output
        assert "same promotion" in invoke(runner, "gate", "show", "rain")
    assert (output / "final.mp4").read_text() == "original"
    assert "final-review (finish): approved" not in invoke(runner, "status", "rain")


def test_check_rejects_diagnostics_without_a_reviewed_product(channel):
    configure_preview(channel)
    manifest = channel / "packs/demo/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["pipelines"]["text"]["stages"][-1]["produces"]["final"]["diagnostic"] = True
    manifest.write_text(yaml.safe_dump(pack))
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1
    assert "non-diagnostic media output" in result.output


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
    install_probe(
        tmp_path,
        monkeypatch,
        {
            "format": {
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                "duration": "60.000",
                "tags": {"major_brand": "qt  ", "compatible_brands": "qt  mp41"},
            },
            "streams": [
                {"codec_type": "video", "width": 16, "height": 9, "side_data_list": [{"rotation": 90}]},
            ],
        },
    )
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
@pytest.mark.parametrize(
    ("suffix", "brand", "codec"),
    [
        ("mp4", None, "mpeg4"),
        ("mp4", "mp42", "mpeg4"),
        ("mov", None, "mpeg4"),
        ("mov", "isom", "qtrle"),
        ("mov", "mp42", "qtrle"),
        ("mov", "mp42", "mpeg4"),
        ("wav", None, None),
    ],
)
def test_builtin_checks_verify_real_media(channel, tmp_path, suffix, brand, codec):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack_dir = manifest.parent
    sample = pack_dir / f"sample.{suffix}"
    inputs = ["-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono"]
    expected_format = "mp4" if suffix == "mov" else suffix
    checks = {"format": {"kind": "format", "format": expected_format}, "audio": {"kind": "audio_present"}}
    if codec:
        inputs += ["-f", "lavfi", "-i", "color=s=32x18:r=10", "-c:v", codec]
        if brand:
            inputs += ["-brand", brand]
        checks["aspect"] = {"kind": "aspect_ratio", "width": 16, "height": 9}
    subprocess.run(["ffmpeg", "-v", "error", *inputs, "-t", "1", str(sample)], check=True)
    checks["duration"] = {"kind": "duration", "min_seconds": 1, "max_seconds": 1}
    stage = pack["pipelines"]["text"]["stages"][1]
    if suffix == "mov":
        sample = sample.rename(sample.with_suffix(".mp4"))
    stage["produces"]["voice"]["path"] = f"voice[1]{sample.suffix}"
    stage["command"] = ["sh", "-c", f'cp {sample.name} "$REEL_STAGING/voice[1]{sample.suffix}"']
    pack["checks"] = {name: {"artifact": "voice", "builtin": check} for name, check in checks.items()}
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    start_video(tmp_path, runner)
    if suffix == "mov":
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code != 0
        assert "expected mp4 content" in result.output
        if brand == "mp42" and codec == "mpeg4":
            assert "QuickTime track handler" in result.output
        assert not Path("videos/rain/artifacts/voice").exists()
    else:
        assert "Waiting for gate 'voice-review'" in invoke(runner, "tick", "rain")
        approve(runner, "voice-review")


def test_builtin_uses_probe_output_when_probe_also_reports_diagnostics(channel, tmp_path, monkeypatch):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack["checks"] = {"voice-audio": {"artifact": "voice", "builtin": {"kind": "audio_present"}}}
    manifest.write_text(yaml.safe_dump(pack))
    install_probe(
        tmp_path,
        monkeypatch,
        {"streams": [{"codec_type": "audio"}]},
        diagnostic="diagnostic while probing the stream",
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'voice-review'" in invoke(runner, "tick", "rain")


def test_clone_status_reports_missing_media_after_a_failed_rerender(channel, tmp_path, monkeypatch):
    manifest = configure_media(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    approve(runner, "voice-review")

    pack = yaml.safe_load(manifest.read_text())
    pack["pipelines"]["text"]["stages"][1]["command"] = ["false"]
    manifest.write_text(yaml.safe_dump(pack))
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code != 0
    assert "Stage 'voice' failed" in result.output

    git(channel, "add", "--all")
    git(
        channel, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit", "-m", "Save channel"
    )
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--", str(channel), str(clone))
    monkeypatch.chdir(clone)
    status = invoke(runner, "status", "rain")
    assert "voice: failed" in status
    assert "Missing artifacts: artifacts/voice/voice[1].wav." in status


@pytest.mark.parametrize(
    ("major", "compatible", "sample_entry"),
    [("MSNV", "MSNVisomiso2avc1", "avc1"), ("zzzz", "zzzziso2mp41", "mp4v"), ("isom", "isom", "avc1")],
)
def test_builtin_accepts_mp4_brands_and_sample_entries(
    channel, tmp_path, monkeypatch, major, compatible, sample_entry
):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack["checks"] = {"format": {"artifact": "voice", "builtin": {"kind": "format", "format": "mp4"}}}
    manifest.write_text(yaml.safe_dump(pack))
    install_probe(
        tmp_path,
        monkeypatch,
        {
            "format": {
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                "tags": {"major_brand": major, "compatible_brands": compatible},
            },
            "streams": [{"codec_type": "video", "codec_tag_string": sample_entry}],
        },
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'voice-review'" in invoke(runner, "tick", "rain")


def configure_probe_check(channel, check):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    pack["checks"] = {"probe": {"artifact": "voice", "builtin": check}}
    manifest.write_text(yaml.safe_dump(pack))


def test_builtin_retries_when_probe_fails_then_recovers(channel, tmp_path, monkeypatch):
    configure_probe_check(channel, {"kind": "audio_present"})
    install_probe(tmp_path, monkeypatch, {}, diagnostic="temporary probe failure", status=1)
    runner = CliRunner()
    start_video(tmp_path, runner)

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "could not be completed" in failed.output
    assert "temporary probe failure" in failed.output

    install_probe(tmp_path, monkeypatch, {"streams": [{"codec_type": "audio"}]})
    assert "Waiting for gate 'voice-review'" in invoke(runner, "tick", "rain")


def test_builtin_rejects_coercible_probe_metadata(channel, tmp_path, monkeypatch):
    configure_probe_check(channel, {"kind": "aspect_ratio", "width": 16, "height": 9})
    stream = {"codec_type": "video", "width": "16", "height": 9, "ignored": {"anything": True}}
    install_probe(tmp_path, monkeypatch, {"streams": [stream]})
    runner = CliRunner()
    start_video(tmp_path, runner)

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "ffprobe returned invalid metadata" in failed.output

    stream["width"] = 16
    install_probe(tmp_path, monkeypatch, {"streams": [stream]})
    assert "Waiting for gate 'voice-review'" in invoke(runner, "tick", "rain")


@pytest.mark.parametrize(
    ("rotation", "expected_ratio", "matches"),
    [(45, (1, 1), True), (45, (16, 9), False), (90, (3, 8), True), (180, (8, 3), True)],
)
def test_builtin_applies_rotation_to_pixel_adjusted_dimensions(
    channel, tmp_path, monkeypatch, rotation, expected_ratio, matches
):
    width, height = expected_ratio
    configure_probe_check(channel, {"kind": "aspect_ratio", "width": width, "height": height})
    install_probe(
        tmp_path,
        monkeypatch,
        {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 16,
                    "height": 9,
                    "sample_aspect_ratio": "3:2",
                    "side_data_list": [{"side_data_type": "Display Matrix", "rotation": rotation}],
                },
            ],
        },
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    if matches:
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'voice-review'" in result.output
    else:
        assert result.exit_code == 1, result.output
        assert "display aspect ratio is 1:1, expected 16:9" in result.output
