import json
import shutil
from hashlib import sha256

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import start_video

from reel import integrity
from reel.agents import AGENT_ADAPTERS
from reel.cli import main
from reel.video import VideoState


class ScriptedAdapter:
    """Each stage uses its own id as model name, so the adapter knows which stage runs."""

    def __init__(self, video):
        self.video = video
        self.calls = []
        self.tamper = None
        self.exit_code = 0

    def run(self, model, prompt, work, log, lock_fd):
        self.calls.append(model)
        if model == "write":
            (work / "script.md").write_text("original\n")
            (work / "scenes").mkdir()
            (work / "scenes/one.md").write_text("scene one\n")
        else:
            if self.tamper is not None:
                self.tamper(self.video)
            (work / "notes.md").write_text("ok\n")
        return self.exit_code


def agent_stage(stage_id, needs, produces):
    return {
        "id": stage_id,
        "executor": "agent",
        "agent": "codex",
        "model": stage_id,
        "prompt": f"{stage_id}.md",
        "needs": needs,
        "produces": produces,
    }


def configure_pack(channel, *, media=False):
    pack = channel / "packs" / "demo"
    (pack / "write.md").write_text("Write a script.\n")
    (pack / "review.md").write_text("Review the script.\n")
    stages = [
        agent_stage("write", ["brief"], {"script": {"path": "script.md"}, "scenes": {"path": "scenes"}}),
        agent_stage("review", ["script"], {"notes": {"path": "notes.md"}}),
    ]
    if media:
        voice = {
            "id": "voice",
            "executor": "command",
            "command": [
                "sh",
                "-c",
                'printf original > "$REEL_STAGING/voice.wav"; echo ran >> "$TEST_VOICE_LOG"',
            ],
            "needs": ["script"],
            "produces": {"voice": {"path": "voice.wav", "media": True}},
        }
        stages.insert(1, voice)
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"text": {"stages": stages}}}))


@pytest.fixture
def adapter(channel, monkeypatch):
    scripted = ScriptedAdapter(channel / "videos/rain")
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", scripted)
    return scripted


def tick(runner):
    return runner.invoke(main, ["tick", "rain"])


def status_lines(runner):
    result = runner.invoke(main, ["status", "rain"])
    assert result.exit_code == 0, result.output
    return dict(line.split(": ", 1) for line in result.output.splitlines() if ": " in line)


def write_tampered(video):
    (video / "artifacts/write/script.md").write_text("tampered\n")


def edit_brief(video):
    (video / "brief.md").write_text("tampered\n")


def delete_script(video):
    (video / "artifacts/write/script.md").unlink()


def edit_scene(video):
    (video / "artifacts/write/scenes/one.md").write_text("tampered\n")


def replace_stage_with_symlink(video):
    official = video / "artifacts/write"
    elsewhere = video.parent / "elsewhere"
    shutil.copytree(official, elsewhere)
    (elsewhere / "script.md").write_text("tampered\n")
    shutil.rmtree(official)
    official.symlink_to(elsewhere, target_is_directory=True)


@pytest.mark.parametrize(
    ("tamper", "artifact"),
    [
        (write_tampered, "artifacts/write/script.md"),
        (edit_brief, "brief.md"),
        (delete_script, "artifacts/write/script.md"),
        (edit_scene, "artifacts/write/scenes"),
        (replace_stage_with_symlink, "artifacts/write/script.md"),
    ],
)
def test_agent_edit_to_an_earlier_artifact_fails_and_is_restored(
    channel, tmp_path, adapter, tamper, artifact
):
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    adapter.tamper = tamper

    result = tick(runner)
    assert result.exit_code == 1, result.output
    assert "Stage 'review' failed" in result.output
    assert artifact in result.output
    assert not (video / "artifacts/write").is_symlink()
    assert (video / "artifacts/write/script.md").read_text() == "original\n"
    assert (video / "artifacts/write/scenes/one.md").read_text() == "scene one\n"
    assert (video / "brief.md").read_text() == "Make a scene about rain.\n"
    assert not (video / "artifacts/review").exists()
    state = VideoState.load(video)
    assert state.stages["write"].status == "complete"
    assert state.stages["review"].status == "failed"
    assert state.stages["review"].failures == 1
    assert status_lines(runner)["review"].startswith("failed")
    assert not list((video / ".staging").glob("guard-*"))

    adapter.tamper = None
    honest = tick(runner)
    assert honest.exit_code == 0, honest.output
    assert (video / "artifacts/write/script.md").read_text() == "original\n"
    assert adapter.calls == ["write", "review", "review"]
    assert status_lines(runner)["review"] == "complete"


def test_failed_agent_run_still_restores_the_earlier_artifact(channel, tmp_path, adapter):
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    first = tick(runner)
    assert first.exit_code == 0, first.output
    (channel / "packs/demo/review.md").write_text("Review again.\n")
    adapter.tamper = write_tampered
    adapter.exit_code = 3

    result = tick(runner)
    assert result.exit_code == 1, result.output
    assert "artifacts/write/script.md" in result.output
    assert (video / "artifacts/write/script.md").read_text() == "original\n"
    assert (video / "artifacts/review/notes.md").read_text() == "ok\n"
    assert VideoState.load(video).stages["review"].status == "failed"


def test_agent_edit_to_media_reruns_its_command_stage(channel, tmp_path, monkeypatch, adapter):
    configure_pack(channel, media=True)
    voice_log = tmp_path / "voice.log"
    monkeypatch.setenv("TEST_VOICE_LOG", str(voice_log))
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    voice = video / "artifacts/voice/voice.wav"

    def tamper_voice(video):
        (video / "artifacts/voice/voice.wav").write_bytes(b"tampered")

    adapter.tamper = tamper_voice
    result = tick(runner)
    assert result.exit_code == 1, result.output
    assert "artifacts/voice/voice.wav" in result.output
    assert voice_log.read_text() == "ran\n"
    state = VideoState.load(video)
    assert state.stages["voice"].status == "pending"
    assert state.stages["review"].status == "failed"
    lines = status_lines(runner)
    assert not lines["voice"].startswith("complete")
    assert not lines["review"].startswith("complete")

    adapter.tamper = None
    honest = tick(runner)
    assert honest.exit_code == 0, honest.output
    assert voice_log.read_text() == "ran\nran\n"
    assert voice.read_bytes() == b"original"
    assert adapter.calls == ["write", "review", "review"]


def test_owner_edit_between_ticks_is_not_tampering(channel, tmp_path, adapter):
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    first = tick(runner)
    assert first.exit_code == 0, first.output
    assert not list((video / ".staging").glob("guard-*"))

    (video / "artifacts/write/script.md").write_text("edited by owner\n")
    edited = tick(runner)
    assert edited.exit_code == 0, edited.output
    assert (video / "artifacts/write/script.md").read_text() == "edited by owner\n"
    assert adapter.calls == ["write", "review", "review"]


@pytest.mark.parametrize("moment", ["agent", "verify", "restore", "saved"])
def test_tick_recovers_after_interrupted_tamper_restore(channel, tmp_path, monkeypatch, adapter, moment):
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    adapter.tamper = write_tampered

    with monkeypatch.context() as patch:
        if moment == "agent":

            def tamper_then_interrupt(video):
                write_tampered(video)
                raise KeyboardInterrupt

            adapter.tamper = tamper_then_interrupt
        elif moment == "verify":
            compare = integrity.changed_artifacts

            def interrupt_verification(before, after):
                if compare(before, after):
                    raise KeyboardInterrupt
                return ()

            patch.setattr(integrity, "changed_artifacts", interrupt_verification)
        elif moment == "restore":
            restore = integrity.restore_text_artifact

            def interrupt_restore(*args, **kwargs):
                restore(*args, **kwargs)
                raise KeyboardInterrupt

            patch.setattr(integrity, "restore_text_artifact", interrupt_restore)
        else:
            save = VideoState.save

            def interrupt_after_failure(state, path):
                save(state, path)
                if state.stages["review"].status == "failed":
                    raise KeyboardInterrupt

            patch.setattr(VideoState, "save", interrupt_after_failure)
        interrupted = tick(runner)
    assert interrupted.exit_code == 1, interrupted.output
    assert "Aborted" in interrupted.output

    adapter.tamper = None
    recovered = tick(runner)
    assert recovered.exit_code == 0, recovered.output
    assert (video / "artifacts/write/script.md").read_text() == "original\n"
    assert adapter.calls == ["write", "review", "review"]
    assert not list((video / ".staging").glob("guard-*"))
    assert status_lines(runner)["review"] == "complete"


def guard_journal(video):
    return video / ".staging/guard-review"


def delete_guard_journal(video):
    write_tampered(video)
    shutil.rmtree(guard_journal(video))


def delete_guard_manifest(video):
    write_tampered(video)
    (guard_journal(video) / "manifest.json").unlink()


def forge_guard_journal(video):
    write_tampered(video)
    journal = guard_journal(video)
    forged = "tampered\n"
    (journal / "backup/artifacts/write/script.md").write_text(forged)
    manifest = json.loads((journal / "manifest.json").read_text())
    manifest["hashes"]["artifacts/write/script.md"] = sha256(forged.encode()).hexdigest()
    (journal / "manifest.json").write_text(json.dumps(manifest))


def corrupt_guard_backup(video):
    (guard_journal(video) / "backup/artifacts/write/script.md").write_text("corrupt\n")


@pytest.mark.parametrize(
    "tamper", [delete_guard_journal, delete_guard_manifest, forge_guard_journal, corrupt_guard_backup]
)
def test_agent_cannot_bypass_verification_through_the_guard_journal(channel, tmp_path, adapter, tamper):
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    adapter.tamper = tamper

    result = tick(runner)
    assert result.exit_code == 1, result.output
    assert "Stage 'review' failed" in result.output
    assert (video / "artifacts/write/script.md").read_text() == "original\n"
    assert not (video / "artifacts/review").exists()
    assert not guard_journal(video).exists()

    adapter.tamper = None
    honest = tick(runner)
    assert honest.exit_code == 0, honest.output
    assert (video / "artifacts/write/script.md").read_text() == "original\n"
    assert adapter.calls == ["write", "review", "review"]


def test_recovery_refuses_a_backup_the_agent_changed(channel, tmp_path, adapter):
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    def corrupt_then_interrupt(video):
        write_tampered(video)
        corrupt_guard_backup(video)
        raise KeyboardInterrupt

    adapter.tamper = corrupt_then_interrupt
    interrupted = tick(runner)
    assert interrupted.exit_code == 1, interrupted.output

    adapter.tamper = None
    refused = tick(runner)
    assert refused.exit_code == 1, refused.output
    assert "artifacts/write/script.md" in refused.output
    assert guard_journal(video).exists()
    assert (video / "artifacts/write/script.md").read_text() == "tampered\n"
    assert adapter.calls == ["write", "review"]


def test_guard_journal_of_single_artifacts_keeps_the_pre_foreach_format(channel, tmp_path, adapter):
    # Only foreach items record an item, so a journal an older harness wrote or
    # reads back for ordinary stages has the same fields.
    configure_pack(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)

    def interrupt(video):
        raise KeyboardInterrupt

    adapter.tamper = interrupt
    assert "Aborted" in tick(runner).output
    manifest = json.loads((guard_journal(channel / "videos/rain") / "manifest.json").read_text())
    assert {key for artifact in manifest["artifacts"] for key in artifact} == {"path", "stage", "media"}
