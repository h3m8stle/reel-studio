import json
import os
import re
import sys
from hashlib import sha256

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import (
    approve_positioning,
    declare_check,
    replacement_positioning,
    set_max_retries,
    start_video,
)

from reel import artifacts
from reel.agents import AGENT_ADAPTERS
from reel.channel import ReelError
from reel.cli import main
from reel.positioning import read_approved_positioning
from reel.video import VideoState


class FakeAdapter:
    def __init__(self):
        self.calls = []
        self.mode = "success"
        self.output = "accepted\n"

    def run(self, model, prompt, work, log, lock_fd):
        previous = work.parent / "previous" / "script.md"
        self.calls.append((model, prompt, previous.read_text() if previous.exists() else None))
        assert not list(work.iterdir())
        if self.mode == "missing":
            return 0
        if self.mode == "exit":
            log.write("adapter diagnostic\n")
            return 7
        if self.mode == "crash":
            (work / "BLOCKED.md").touch()
            log.write("process crashed\n")
            return 8
        if self.mode == "symlink":
            (work / "BLOCKED.md").symlink_to(previous)
        elif self.mode == "blocked":
            (work / "BLOCKED.md").write_text("The brief needs a source.\n")
        (work / "script.md").write_text("bad\n" if self.mode == "check" else self.output)
        return 0


@pytest.fixture
def agent_pack(channel):
    pack = channel / "packs" / "demo"
    (pack / "write.md").write_text("Write a short script.\n")
    (pack / "guidance.md").write_text("Use a concrete detail.\n")
    stage = {
        "id": "write",
        "executor": "agent",
        "agent": "codex",
        "model": "test-model",
        "prompt": "write.md",
        "uses": ["guidance.md"],
        "needs": ["brief"],
        "produces": {"script": {"path": "script.md"}},
    }
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"text": {"stages": [stage]}}}))
    return pack


@pytest.fixture
def fake_adapter(monkeypatch):
    adapter = FakeAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    return adapter


def test_agent_receives_pinned_identity_and_runs_again_for_changed_prompt_and_model(
    channel, tmp_path, agent_pack, fake_adapter
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    draft = channel / "g1" / "positioning.yaml"
    original = draft.read_text()
    updated = original.replace("goal:", "goal: Updated after video creation on the subject of ")
    draft.write_text(updated)
    revision = sha256(updated.encode()).hexdigest()
    approved = runner.invoke(main, ["g1", "approve", revision, "--by", "Demo Owner"])
    assert approved.exit_code == 0, approved.output

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    [(model, prompt, previous)] = fake_adapter.calls
    assert model == "test-model"
    assert original in prompt
    assert updated not in prompt
    assert "Write a short script." in prompt
    assert "at most 4096 bytes" in prompt
    assert str(channel / "videos/rain/brief.md") in prompt
    context_json = prompt.split("Stage context (JSON):\n", 1)[1].split("\n\n", 1)[0]
    assert json.loads(context_json)["uses"] == {"guidance.md": str(agent_pack / "guidance.md")}
    assert previous is None
    assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "accepted\n"
    unchanged = runner.invoke(main, ["tick", "rain"])
    assert unchanged.exit_code == 0, unchanged.output
    assert len(fake_adapter.calls) == 1

    (agent_pack / "write.md").write_text("Write a revised script.\n")
    changed_prompt = runner.invoke(main, ["tick", "rain"])
    assert changed_prompt.exit_code == 0, changed_prompt.output
    assert "Write a revised script." in fake_adapter.calls[1][1]

    manifest = agent_pack / "pack.yaml"
    manifest.write_text(manifest.read_text().replace("test-model", "other-model"))
    changed_model = runner.invoke(main, ["tick", "rain"])
    assert changed_model.exit_code == 0, changed_model.output
    assert fake_adapter.calls[2][0] == "other-model"

    (agent_pack / "guidance.md").write_text("Use a different detail.\n")
    fake_adapter.mode = "exit"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "exited with status 7" in failed.output

    fake_adapter.mode = "success"
    retried = runner.invoke(main, ["tick", "rain"])
    assert retried.exit_code == 0, retried.output
    assert len(fake_adapter.calls) == 5
    assert original in fake_adapter.calls[-1][1]
    assert updated not in fake_adapter.calls[-1][1]


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("missing", "Missing artifact 'script': script.md"),
        ("exit", "exited with status 7: adapter diagnostic"),
        ("crash", "exited with status 8: process crashed"),
        ("blocked", "The brief needs a source."),
        ("symlink", "BLOCKED.md must be a regular UTF-8 file"),
    ],
)
def test_agent_failures_leave_the_official_artifact_unpromoted(
    channel, tmp_path, agent_pack, fake_adapter, mode, message
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    fake_adapter.mode = mode
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert message in result.output
    if mode == "crash":
        assert "BLOCKED.md must explain why the stage is blocked" in result.output
    video = channel / "videos/rain"
    assert not (video / "artifacts/write/script.md").exists()
    assert message in runner.invoke(main, ["status", "rain"]).output


@pytest.mark.parametrize("saved_detail", ["present", "missing", "symlink", "invalid"])
def test_cached_check_rejection_remains_diagnosable_after_retries(
    channel, tmp_path, agent_pack, fake_adapter, saved_detail
):
    runner = CliRunner()
    set_max_retries(channel, 2)
    reason = "CHECK-DETAIL: line 1 has no source"
    checker = agent_pack / "citations.sh"
    checker.write_text(f"printf . >> citations.runs\nprintf '%s\\n' '{reason}' >&2\nexit 1\n")
    declare_check(agent_pack, "pack.yaml", "citations", "script", ["sh", checker.name], uses=[checker.name])
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 1, first.output
    assert reason in first.output

    files = list((video / ".staging/check-details").glob("*.txt"))
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE-DIAGNOSTIC")
    for detail in files:
        if saved_detail == "missing":
            detail.unlink()
        elif saved_detail == "symlink":
            detail.unlink()
            detail.symlink_to(outside)
        elif saved_detail == "invalid":
            detail.write_bytes(b"\xff")
    problem = "rejection detail file missing" if saved_detail == "missing" else "rejection detail unavailable"

    for _ in range(2):
        retry = runner.invoke(main, ["tick", "rain"])
        assert retry.exit_code == 1, retry.output
        assert "cached result" in retry.output
        if saved_detail == "present":
            assert reason in retry.output
        else:
            assert problem in retry.output
            assert reason not in retry.output
            assert "OUTSIDE-DIAGNOSTIC" not in retry.output
    assert "retries exhausted" in retry.output

    status = CliRunner().invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "write: failed" in status.output
    assert "Check pack demo/citations did not pass for artifact 'script'" in status.output
    if saved_detail == "present":
        assert reason in status.output
        [detail] = files
        assert reason in detail.read_text()
    else:
        assert problem in status.output
        assert reason not in status.output
        assert "OUTSIDE-DIAGNOSTIC" not in status.output
    assert len(fake_adapter.calls) == 3
    assert (agent_pack / "citations.runs").read_text() == "."
    assert reason not in (video / "state.json").read_text()
    assert not (video / "artifacts/write/script.md").exists()


@pytest.mark.parametrize("changed", ["artifact", "definition"])
def test_cached_check_detail_uses_current_identity(channel, tmp_path, agent_pack, fake_adapter, changed):
    runner = CliRunner()
    set_max_retries(channel, 3)
    checker = agent_pack / "citations.sh"

    def write_checker(version):
        checker.write_text(
            f'printf . >> citations.runs\nprintf "{version}: %s\\n" "$(cat "$REEL_ARTIFACT")"\nexit 1\n'
        )

    write_checker("v1")
    declare_check(agent_pack, "pack.yaml", "citations", "script", ["sh", checker.name], uses=[checker.name])
    start_video(tmp_path, runner)
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 1, first.output
    assert "v1: accepted" in first.output
    store = channel / "videos/rain/.staging/check-details"
    [original] = store.glob("*.txt")

    if changed == "artifact":
        fake_adapter.output = "revised\n"
        expected = "v1: revised"
    else:
        write_checker("v2")
        expected = "v2: accepted"
    for cached in (False, True):
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 1, result.output
        assert ("cached result" in result.output) is cached
        assert expected in result.output
        assert "v1: accepted" not in result.output

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert expected in status.output
    assert "v1: accepted" not in status.output
    assert original.read_text() == "v1: accepted"
    assert (agent_pack / "citations.runs").read_text() == ".."


def test_advisory_check_detail_is_not_a_failed_stage_diagnostic(channel, tmp_path, agent_pack, fake_adapter):
    runner = CliRunner()
    for name, blocking in (("style", False), ("citations", True)):
        path = agent_pack / f"{name}.sh"
        path.write_text(f"printf . >> {name}.runs\nprintf '%s\\n' 'DETAIL: {name}'\nexit 1\n")
        declare_check(
            agent_pack, "pack.yaml", name, "script", ["sh", path.name], uses=[path.name], blocking=blocking
        )
    start_video(tmp_path, runner)
    for _ in range(2):
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 1, tick.output
        assert "DETAIL: style" in tick.output
        assert "DETAIL: citations" in tick.output
    assert "cached result: DETAIL: style" in tick.output

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "DETAIL: citations" in status.output
    assert "DETAIL: style" not in status.output
    assert (agent_pack / "style.runs").read_text() == "."
    assert (agent_pack / "citations.runs").read_text() == "."


def test_check_details_do_not_follow_external_video_storage(channel, tmp_path, agent_pack, fake_adapter):
    runner = CliRunner()
    set_max_retries(channel, 3)
    checker = agent_pack / "citations.sh"
    checker.write_text('printf . >> citations.runs\ncat "$REEL_ARTIFACT"\nexit 1\n')
    declare_check(agent_pack, "pack.yaml", "citations", "script", ["sh", checker.name], uses=[checker.name])
    start_video(tmp_path, runner)
    fake_adapter.output = "ORIGINAL-DIAGNOSTIC\n"
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 1, first.output
    assert "ORIGINAL-DIAGNOSTIC" in first.output

    videos = channel / "videos"
    storage = videos.rename(tmp_path / "storage")
    videos.symlink_to(storage, target_is_directory=True)
    store = storage / "rain/.staging/check-details"
    [original] = store.glob("*.txt")
    for args in (["status", "rain"], ["tick", "rain"]):
        result = runner.invoke(main, args)
        assert result.exit_code == (0 if args[0] == "status" else 1), result.output
        assert "rejection detail unavailable" in result.output
        assert "ORIGINAL-DIAGNOSTIC" not in result.output
    assert "cached result" in result.output

    fake_adapter.output = "REVISED-DIAGNOSTIC\n"
    fresh = runner.invoke(main, ["tick", "rain"])
    assert fresh.exit_code == 1, fresh.output
    assert "REVISED-DIAGNOSTIC" in fresh.output
    assert list(store.glob("*.txt")) == [original]
    assert original.read_text() == "ORIGINAL-DIAGNOSTIC"
    assert (agent_pack / "citations.runs").read_text() == ".."


def test_reject_uses_exact_previous_output_until_checked_replacement_promotes(
    channel, tmp_path, agent_pack, fake_adapter
):
    runner = CliRunner()
    set_max_retries(channel, 1)
    manifest = agent_pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["pipelines"]["text"]["stages"][0]["gate"] = "g2"
    manifest.write_text(yaml.safe_dump(config))
    declare_check(
        agent_pack,
        "pack.yaml",
        "accepted-script",
        "script",
        ["sh", "-c", 'grep -qx accepted "$REEL_ARTIFACT"'],
    )
    start_video(tmp_path, runner)
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    gate = runner.invoke(main, ["gate", "show", "rain", "g2"])
    [revision] = re.findall(r"Revision: ([0-9a-f]{64})", gate.output)
    rejected = runner.invoke(
        main, ["reject", "rain", "g2", revision, "--note", "Add context about the rain."]
    )
    assert rejected.exit_code == 0, rejected.output

    video = channel / "videos/rain"
    official = video / "artifacts/write/script.md"
    original_manifest = manifest.read_text()
    manifest.write_text(original_manifest.replace("path: script.md", "path: draft.md"))
    renamed = runner.invoke(main, ["tick", "rain"])
    assert renamed.exit_code == 1, renamed.output
    assert "restore the previous declaration too" in renamed.output
    manifest.write_text(original_manifest)

    official.write_text("edited after rejection\n")
    changed = runner.invoke(main, ["tick", "rain"])
    assert changed.exit_code == 1, changed.output
    assert f"Restore the artifacts for rejected gate 'g2' revision {revision}" in changed.output
    assert len(fake_adapter.calls) == 1
    official.write_text("accepted\n")

    original_positioning = (channel / "g1/positioning.yaml").read_text()
    replacement = replacement_positioning(channel)
    approve_positioning(channel, runner, replacement)
    fake_adapter.mode = "check"
    failed_check = runner.invoke(main, ["tick", "rain"])
    assert failed_check.exit_code == 1, failed_check.output
    assert "accepted-script" in failed_check.output
    assert official.read_text() == "accepted\n"

    fake_adapter.mode = "success"
    retried = runner.invoke(main, ["tick", "rain"])
    assert retried.exit_code == 0, retried.output
    for _, prompt, previous in fake_adapter.calls[1:]:
        assert original_positioning in prompt
        assert replacement not in prompt
        assert previous == "accepted\n"
        assert "Add context about the rain." in prompt
        assert "/previous/script.md" in prompt
    assert "Add context about the rain." in runner.invoke(main, ["gate", "show", "rain", "g2"]).output

    (agent_pack / "write.md").write_text("Trigger a separate rerun.\n")
    rerun = runner.invoke(main, ["tick", "rain"])
    assert rerun.exit_code == 0, rerun.output
    assert "Add context about the rain." not in fake_adapter.calls[-1][1]
    assert fake_adapter.calls[-1][2] is None


def test_switch_to_an_inactive_approved_positioning_before_first_tick(
    channel, tmp_path, agent_pack, fake_adapter
):
    runner = CliRunner()
    original = (channel / "g1/positioning.yaml").read_text()
    revision_a = sha256(original.encode()).hexdigest()
    revision_b = approve_positioning(channel, runner, replacement_positioning(channel))
    manifest = agent_pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["pipelines"]["text"]["stages"][0]["gate"] = "g2"
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    before_status = runner.invoke(main, ["status", "rain"])
    assert before_status.exit_code == 0, before_status.output
    assert f"G1 revision: {revision_b}" in before_status.output

    before = (video / "state.json").read_bytes()
    unapproved = runner.invoke(main, ["g1", "switch", "rain", "0" * 64])
    assert unapproved.exit_code == 1, unapproved.output
    assert "Missing or invalid G1 approval" in unapproved.output
    inside_stage = runner.invoke(main, ["g1", "switch", "rain", revision_a], env={"REEL_IN_STAGE": "1"})
    assert inside_stage.exit_code == 1, inside_stage.output
    assert "from inside a Reel stage" in inside_stage.output
    assert (video / "state.json").read_bytes() == before

    switched = runner.invoke(main, ["g1", "switch", "rain", revision_a])
    assert switched.exit_code == 0, switched.output
    after_status = runner.invoke(main, ["status", "rain"])
    assert after_status.exit_code == 0, after_status.output
    assert f"G1 revision: {revision_a}" in after_status.output
    state = VideoState.load(video)
    [change] = state.g1_history
    assert (change.previous_revision, change.revision, change.return_to) == (revision_b, revision_a, "g2")
    assert change.changed_at.isoformat().endswith("+00:00")

    after = (video / "state.json").read_bytes()
    repeated = runner.invoke(main, ["g1", "switch", "rain", revision_a])
    assert repeated.exit_code == 0, repeated.output
    assert (video / "state.json").read_bytes() == after
    assert (channel / "g1/active").read_text().strip() == revision_b

    ran = runner.invoke(main, ["tick", "rain"])
    assert ran.exit_code == 0, ran.output
    assert "Waiting for gate 'g2'" in ran.output
    assert original in fake_adapter.calls[-1][1]

    shown = runner.invoke(main, ["gate", "show", "rain", "g2"])
    [old_ticket] = re.findall(r"Revision: ([0-9a-f]{64})", shown.output)
    switched_back = runner.invoke(main, ["g1", "switch", "rain", revision_b])
    assert switched_back.exit_code == 0, switched_back.output
    stale = runner.invoke(main, ["approve", "rain", "g2", old_ticket])
    assert stale.exit_code == 1, stale.output
    assert "does not match" in stale.output


def test_switch_preserves_a_pending_rejection_under_the_new_identity(
    channel, tmp_path, agent_pack, fake_adapter
):
    runner = CliRunner()
    manifest = agent_pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["pipelines"]["text"]["stages"][0]["gate"] = "g2"
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, runner)
    ran = runner.invoke(main, ["tick", "rain"])
    assert ran.exit_code == 0, ran.output
    gate = runner.invoke(main, ["gate", "show", "rain", "g2"])
    [old_ticket] = re.findall(r"Revision: ([0-9a-f]{64})", gate.output)
    rejected = runner.invoke(main, ["reject", "rain", "g2", old_ticket, "--note", "Explain the rainfall."])
    assert rejected.exit_code == 0, rejected.output

    replacement = replacement_positioning(channel)
    revision = approve_positioning(channel, runner, replacement)
    switched = runner.invoke(main, ["g1", "switch", "rain", revision])
    assert switched.exit_code == 0, switched.output
    ran = runner.invoke(main, ["tick", "rain"])
    assert ran.exit_code == 0, ran.output
    assert "Waiting for gate 'g2'" in ran.output
    _, prompt, previous = fake_adapter.calls[-1]
    assert "Explain the rainfall." in prompt
    assert replacement in prompt
    assert previous == "accepted\n"


@pytest.mark.parametrize("state_saved", [False, True])
def test_tick_recovers_agent_rejection_after_interrupted_promotion(
    channel, tmp_path, monkeypatch, agent_pack, fake_adapter, state_saved
):
    runner = CliRunner()
    manifest = agent_pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["pipelines"]["text"]["stages"][0]["gate"] = "g2"
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, runner)
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    gate = runner.invoke(main, ["gate", "show", "rain", "g2"])
    assert gate.exit_code == 0, gate.output
    [revision] = re.findall(r"Revision: ([0-9a-f]{64})", gate.output)
    rejected = runner.invoke(main, ["reject", "rain", "g2", revision, "--note", "Add context."])
    assert rejected.exit_code == 0, rejected.output

    fake_adapter.output = "new script\n"
    save = VideoState.save

    def interrupt_completion(state, path):
        if state.stages["write"].status != "complete":
            save(state, path)
            return
        if state_saved:
            save(state, path)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt_completion)
        interrupted = runner.invoke(main, ["tick", "rain"])
    assert interrupted.exit_code == 1, interrupted.output
    assert "Aborted" in interrupted.output

    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    artifact = channel / "videos/rain/artifacts/write/script.md"
    assert artifact.read_text() == "new script\n"
    assert len(fake_adapter.calls) == (2 if state_saved else 3)
    for _, prompt, previous in fake_adapter.calls[1:]:
        assert previous == "accepted\n"
        assert "Add context." in prompt

    (agent_pack / "write.md").write_text("Start a new run.\n")
    rerun = runner.invoke(main, ["tick", "rain"])
    assert rerun.exit_code == 0, rerun.output
    assert fake_adapter.calls[-1][2] is None
    assert "Add context." not in fake_adapter.calls[-1][1]


@pytest.mark.parametrize("change", ["executor", "gate"])
def test_pending_rejection_follows_the_gate_when_pack_changes(tmp_path, agent_pack, fake_adapter, change):
    runner = CliRunner()
    manifest = agent_pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stage = config["pipelines"]["text"]["stages"][0]
    stage["gate"] = "g2"
    gated_agent = yaml.safe_dump(config)
    if change == "executor":
        for field in ("agent", "model", "prompt"):
            del stage[field]
        stage.update(executor="command", command=["sh", "write.sh"], uses=["write.sh"])
    manifest.write_text(yaml.safe_dump(config))
    start_video(tmp_path, runner)
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    gate = runner.invoke(main, ["gate", "show", "rain", "g2"])
    assert gate.exit_code == 0, gate.output
    [revision] = re.findall(r"Revision: ([0-9a-f]{64})", gate.output)
    rejected = runner.invoke(main, ["reject", "rain", "g2", revision, "--note", "Add context."])
    assert rejected.exit_code == 0, rejected.output

    if change == "gate":
        del stage["gate"]
        manifest.write_text(yaml.safe_dump(config))
        ungated = runner.invoke(main, ["tick", "rain"])
        assert ungated.exit_code == 0, ungated.output

    manifest.write_text(gated_agent)
    retried = runner.invoke(main, ["tick", "rain"])
    assert retried.exit_code == 0, retried.output
    _, prompt, previous = fake_adapter.calls[-1]
    if change == "executor":
        assert "Add context." in prompt
        assert previous == "Make a scene about rain.\n"
    else:
        assert "Add context." not in prompt
        assert previous is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("input", "cannot use media artifact 'media'"),
        ("output", "cannot produce media artifacts"),
        ("reserved", "reserves BLOCKED.md in staging"),
        ("prompt", "Expected a relative path"),
        ("encoding", "must be UTF-8"),
        ("model", "has an invalid model"),
    ],
)
def test_check_rejects_invalid_agent_stages(agent_pack, tmp_path, change, message):
    manifest = agent_pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stages = config["pipelines"]["text"]["stages"]
    stage = stages[0]
    if change == "input":
        stage["needs"].append("media")
        stages.append(
            {
                "id": "render",
                "executor": "command",
                "command": ["true"],
                "produces": {"media": {"path": "voice.wav", "media": True}},
            }
        )
    elif change == "output":
        stage["produces"]["script"]["media"] = True
    elif change == "reserved":
        stage["produces"]["script"]["path"] = "blocked.MD/script.md"
    elif change == "prompt":
        stage["prompt"] = "../outside.md"
    elif change == "model":
        stage["model"] = " test-model "
    else:
        (agent_pack / "write.md").write_bytes(b"\xff")
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 1, checked.output
    assert message in checked.output
    if change in {"model", "encoding"}:
        assert "Pipeline demo.text:" in checked.output
        brief = tmp_path / "brief.md"
        brief.write_text("Make a scene about rain.\n")
        created = runner.invoke(main, ["new", "rain", "--pipeline", "demo.text", "--brief", str(brief)])
        assert created.exit_code == 1, created.output
        assert message in created.output


def test_check_requires_a_regular_prompt_at_open_time(agent_pack, monkeypatch):
    prompt = agent_pack / "write.md"

    def replace_before_open(path, flags, **kwargs):
        if path == prompt.name:
            prompt.unlink()
            prompt.mkdir()
        return os.open(path, flags, **kwargs)

    monkeypatch.setattr(artifacts, "open_fd", replace_before_open)
    checked = CliRunner().invoke(main, ["check"])
    assert checked.exit_code == 1, checked.output
    assert isinstance(checked.exception, SystemExit), checked.exception
    assert "Error: Pipeline demo.text:" in checked.output
    assert "prompt 'write.md' must be a regular file" in checked.output


@pytest.mark.parametrize("problem", ["unpinned", "wrong-hash"])
def test_agent_refuses_missing_or_modified_pinned_identity(
    channel, tmp_path, agent_pack, fake_adapter, problem
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    state = channel / "videos/rain/state.json"
    values = json.loads(state.read_text())
    if problem == "unpinned":
        del values["g1_revision"]
        state.write_text(json.dumps(values))
        expected = "no pinned G1 revision"
    else:
        snapshot = channel / "g1/revisions" / f"{values['g1_revision']}.yaml"
        snapshot.write_text(snapshot.read_text() + "# edit\n")
        expected = "does not match its approved revision"
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert expected in result.output
    assert not fake_adapter.calls


def test_g1_snapshot_reader_rejects_revision_with_path_components(channel):
    with pytest.raises(ReelError, match="Expected a SHA-256 hash"):
        read_approved_positioning(channel, "../positioning")


@pytest.mark.parametrize("login", ["chatgpt", "api-key", "permission-error"])
def test_codex_adapter_requires_chatgpt_and_guards_subprocess(
    channel, tmp_path, agent_pack, monkeypatch, login
):
    runner = CliRunner()
    set_max_retries(channel, 0)
    storage = tmp_path / "storage"
    storage.mkdir()
    (channel / "videos").symlink_to(storage, target_is_directory=True)
    start_video(tmp_path, runner)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    codex = fake_bin / "codex"
    codex.write_text(
        f"""#!{sys.executable}
import os
import sys
from pathlib import Path

assert os.environ["REEL_IN_STAGE"] == "1"
assert "CODEX_API_KEY" not in os.environ
assert "OPENAI_API_KEY" not in os.environ
assert 'model_provider="openai"' in sys.argv
if sys.argv[-2:] == ["login", "status"]:
    if os.environ["REEL_TEST_CHATGPT_LOGIN"] == "yes":
        print("Logged in using ChatGPT")
    else:
        print("Logged in using an API key")
    sys.exit(0)
assert os.environ["REEL_TEST_CHATGPT_LOGIN"] == "yes"
assert sys.argv[-3:] == ["--model=test-model", "--", "-"]
assert sys.argv[sys.argv.index("--sandbox") + 1] == "danger-full-access"
assert "--skip-git-repo-check" in sys.argv
assert 'approval_policy="never"' in sys.argv
assert 'shell_environment_policy.set.REEL_IN_STAGE="1"' in sys.argv
assert Path.cwd().name == "work"
assert not any((parent / ".git").exists() for parent in Path.cwd().parents)
assert "Write a short script." in sys.stdin.read()
Path("script.md").write_text("Codex adapter wrote this.\\n")
"""
    )
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin), prepend=":")
    monkeypatch.setenv("CODEX_API_KEY", "test-only")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("REEL_TEST_CHATGPT_LOGIN", "no" if login == "api-key" else "yes")

    def deny_launch(*args, **kwargs):
        raise PermissionError("test permission failure")

    with monkeypatch.context() as patch:
        if login == "permission-error":
            patch.setattr("reel.agents.run", deny_launch)
        result = runner.invoke(main, ["tick", "rain"])
    official = storage / "rain/artifacts/write/script.md"
    if login == "chatgpt":
        assert result.exit_code == 0, result.output
        assert official.read_text() == "Codex adapter wrote this.\n"
    else:
        assert result.exit_code == 1, result.output
        message = (
            "requires a ChatGPT login" if login == "api-key" else "Cannot launch Codex to check its login"
        )
        assert message in result.output
        assert not official.exists()
        monkeypatch.setenv("REEL_TEST_CHATGPT_LOGIN", "yes")
        retried = runner.invoke(main, ["tick", "rain"])
        assert retried.exit_code == 0, retried.output
        assert official.read_text() == "Codex adapter wrote this.\n"


@pytest.mark.parametrize(("agent", "key"), [("claude", "ANTHROPIC_API_KEY"), ("agy", "GEMINI_API_KEY")])
def test_subscription_adapter_blocks_wrong_login_then_promotes_checked_text(
    channel, tmp_path, agent_pack, monkeypatch, agent, key
):
    manifest = agent_pack / "pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["pipelines"]["text"]["stages"][0]["agent"] = agent
    manifest.write_text(yaml.safe_dump(pack))
    declare_check(
        agent_pack,
        "pack.yaml",
        "script-checked",
        "script",
        ["sh", "-c", 'grep -qx "Rain clouds gather." "$REEL_ARTIFACT"'],
    )
    set_max_retries(channel, 0)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    cli = fake_bin / agent
    cli.write_text(
        f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

assert os.environ["REEL_IN_STAGE"] == "1"
assert {key!r} not in os.environ
args = sys.argv[1:]
owner_login = os.environ["REEL_TEST_SUBSCRIPTION_LOGIN"] == "yes"
if args[-3:] == ["auth", "status", "--json"]:
    print(json.dumps({{"loggedIn": True, "apiProvider": "firstParty",
                       "authMethod": "claude.ai" if owner_login else "apiKey"}}))
    sys.exit(0)
if args[-2:] == ["login", "--status"]:
    if os.environ["REEL_TEST_SUBSCRIPTION_LOGIN"] == "key-config":
        print("GEMINI_API_KEY must be set when modelProvider is gemini.", file=sys.stderr)
        sys.exit(1)
    method = "Google OAuth" if owner_login else "Google Cloud"
    print(f"Signed in as test@example.invalid ({{method}}).")
    sys.exit(0)
assert owner_login
assert "--model=test-model" in args
prompt = sys.stdin.read()
if {agent!r} == "agy":
    prompt = json.loads(prompt)["message"]["content"]
else:
    if "--allowedTools=Read" not in args:
        print("The declared brief is outside the permitted working directory.")
        sys.exit(0)
    if json.dumps(str(Path.cwd()), ensure_ascii=False) not in prompt:
        print("Cannot locate staging relative to the enclosing repository.")
        sys.exit(0)
context = json.loads(prompt.split("Stage context (JSON):\\n")[1].split("\\n\\n")[0])
assert Path(context["inputs"]["brief"]).read_text() == "Make a scene about rain.\\n"
Path(context["outputs"]["script"]).write_text("Rain clouds gather.\\n")
"""
    )
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin), prepend=":")
    monkeypatch.setenv(key, "test-only")
    monkeypatch.setenv("REEL_TEST_SUBSCRIPTION_LOGIN", "no")
    runner = CliRunner()
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    start_video(tmp_path, runner)

    refused = runner.invoke(main, ["tick", "rain"])
    official = channel / "videos/rain/artifacts/write/script.md"
    assert refused.exit_code == 1, refused.output
    assert "subscription" in refused.output
    assert "test@example.invalid" not in refused.output
    assert not official.exists()

    if agent == "agy":
        monkeypatch.setenv("REEL_TEST_SUBSCRIPTION_LOGIN", "key-config")
        refused = runner.invoke(main, ["tick", "rain"])
        assert refused.exit_code == 1, refused.output
        assert "Remove the modelProvider: gemini override" in refused.output
        assert not official.exists()

    monkeypatch.setenv("REEL_TEST_SUBSCRIPTION_LOGIN", "yes")
    retried = runner.invoke(main, ["tick", "rain"])
    assert retried.exit_code == 0, retried.output
    assert official.read_text() == "Rain clouds gather.\n"
