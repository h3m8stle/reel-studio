from hashlib import sha256
from json import dumps, loads
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import approve_positioning, declare_check, replacement_positioning
from test_handoff import use_final_gate
from test_media import invoke

from reel import checks as checks_module
from reel import video as video_module
from reel.cli import main
from reel.positioning import read_active_g1_revision


def finish(runner, video, *, approve_final=True):
    for gate in ("voice-review", "g3"):
        invoke(runner, "tick", video)
        revision = gate_revision(runner, video, gate)
        if gate != "g3" or approve_final:
            invoke(runner, "approve", video, gate, revision)
    return revision


def gate_revision(runner, video, gate):
    shown = invoke(runner, "gate", "show", video, gate)
    return next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )


def new_video(runner, tmp_path, video):
    brief = tmp_path / "brief.md"
    brief.write_text("How rain falls.\n")
    invoke(runner, "new", video, "--pipeline", "demo.text", "--brief", str(brief))


def tighten(channel, runner, *, baseline, dossier=None):
    draft = replacement_positioning(channel) if dossier is None else dossier
    (channel / "g1/positioning.yaml").write_text(draft)
    target = sha256(draft.encode()).hexdigest()
    listing = invoke(runner, "g1", "approve", target, "--by", "Owner", "--tightens-boundary-from", baseline)
    review = invoke(runner, "g1", "review")
    review_id = next(
        line.removeprefix("Boundary review: ")
        for line in review.splitlines()
        if line.startswith("Boundary review: ")
    )
    return target, review_id, listing


def refuse(runner, message, *args):
    result = runner.invoke(main, args)
    assert result.exit_code == 1, result.output
    assert message in result.output


def read_state(channel, video):
    return loads((channel / "videos" / video / "state.json").read_bytes())


def channel_snapshot(channel):
    return {
        path.relative_to(channel): (path.stat().st_mtime_ns, None if path.is_dir() else path.read_bytes())
        for path in channel.rglob("*")
    }


@pytest.mark.parametrize("decision", ["pending", "held"])
def test_status_and_tick_report_boundary_review(channel, tmp_path, monkeypatch, decision):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    invoke(runner, "tick", "rain")
    invoke(runner, "approve", "rain", "voice-review", gate_revision(runner, "rain", "voice-review"))
    baseline = read_active_g1_revision(channel)
    target, review_id, _ = tighten(channel, runner, baseline=baseline)
    if decision == "held":
        invoke(runner, "g1", "review", "hold", review_id, "rain")

    notice = f"G1 boundary review {review_id}: {decision}. Run reel g1 review."
    before = channel_snapshot(channel)
    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert channel_snapshot(channel) == before
    assert status.stdout.splitlines().count(notice) == 1
    assert "voice-review (voice): approved" in status.stdout

    dispatch = video_module.run_command_process

    def observe_dispatch(*args, **kwargs):
        click.echo("Stage dispatched", err=True)
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(video_module, "run_command_process", observe_dispatch)
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    assert tick.stderr.splitlines() == [f"Warning: {notice}", "Stage dispatched"]
    assert "Waiting for gate 'g3'" in tick.stdout
    assert (channel / "videos/rain/artifacts/finish/final.mp4").read_bytes() == b"final\n"
    assert read_state(channel, "rain")["g1_revision"] == baseline

    revision = gate_revision(runner, "rain", "g3")
    refuse(runner, "G1 boundary review", "approve", "rain", "g3", revision)
    refuse(runner, "G1 boundary review", "handoff", "rain")
    if decision == "held":
        invoke(runner, "g1", "switch", "rain", target, "--return-to", "g3", "--review", review_id)
        assert read_state(channel, "rain")["g1_revision"] == target
    else:
        invoke(runner, "g1", "review", "continue", review_id, "rain")
        assert read_state(channel, "rain")["g1_revision"] == baseline

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "boundary review" not in status.output
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    assert "boundary review" not in tick.output
    assert "Waiting for gate 'g3'" in tick.stdout


@pytest.mark.parametrize("damage", ["invalid-record", "not-a-file"])
@pytest.mark.parametrize("command", ["status", "tick"])
def test_commands_fail_when_boundary_review_cannot_be_read(channel, tmp_path, damage, command):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    target, _, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    active = channel / "g1/active"
    if damage == "invalid-record":
        active.write_text(dumps({"revision": target, "boundary_review": {"id": "wrong"}}))
    else:
        active.unlink()
        active.mkdir()

    result = runner.invoke(main, [command, "rain"])
    assert result.exit_code == 1, result.output
    assert "active g1 revision" in result.stderr.lower()
    assert not (channel / "videos/rain/artifacts").exists()


def remove_video_id(channel, name="rain"):
    state = read_state(channel, name)
    del state["video_id"]
    path = channel / "videos" / name / "state.json"
    path.write_text(dumps(state))
    return path


@pytest.mark.parametrize("command", ["tick", "approve"])
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_linked_legacy_state_is_untouched_even_on_idle_tick(channel, tmp_path, command, link):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain", approve_final=command == "tick")
    path = remove_video_id(channel)
    external = path.rename(tmp_path / "outside.json")
    before = external.read_bytes()
    if link == "symlink":
        path.symlink_to(external)
    else:
        path.hardlink_to(external)
    args = ("g3", revision) if command == "approve" else ()
    refuse(runner, "Video state must be an independent file", command, "rain", *args)
    assert path.samefile(external)
    assert external.read_bytes() == before


def test_external_storage_supports_production_but_not_tightening(channel, tmp_path):
    use_final_gate(channel)
    runner = CliRunner()
    storage = tmp_path / "storage"
    storage.mkdir()
    (channel / "videos").symlink_to(storage, target_is_directory=True)
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain")
    assert read_state(channel, "rain")["gates"]["g3"]["approved_revision"] == revision
    baseline = read_active_g1_revision(channel)
    draft = replacement_positioning(channel)
    (channel / "g1/positioning.yaml").write_text(draft)
    target = sha256(draft.encode()).hexdigest()
    active = channel / "g1/active"
    before = active.read_bytes()
    args = ("g1", "approve", target, "--by", "Owner", "--tightens-boundary-from", baseline)
    refuse(runner, "outside the channel", *args)
    assert active.read_bytes() == before


@pytest.mark.parametrize("held", [False, True])
def test_relocated_video_still_needs_boundary_clearance(channel, tmp_path, held):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain", approve_final=False)
    _, review_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    if held:
        invoke(runner, "g1", "review", "hold", review_id, "rain")
    videos = channel / "videos"
    storage = videos.rename(tmp_path / "storage")
    (storage / "rain").rename(storage / "renamed")
    videos.symlink_to(storage, target_is_directory=True)
    before = read_state(channel, "renamed")
    refuse(runner, "G1 boundary review", "approve", "renamed", "g3", revision)
    assert read_state(channel, "renamed") == before


def test_tightening_blocks_unhanded_videos_until_owner_decides(channel, tmp_path, monkeypatch):
    use_final_gate(channel)
    runner = CliRunner()
    baseline = read_active_g1_revision(channel)
    for name in ("handed", "keep", "revise"):
        new_video(runner, tmp_path, name)
    finish(runner, "handed")
    invoke(runner, "handoff", "handed")
    handed = remove_video_id(channel, "handed")
    handed_bytes = handed.read_bytes()
    keep_revision = finish(runner, "keep")
    final = channel / "videos/keep/artifacts/finish/final.mp4"
    original = final.read_bytes()
    revise_revision = finish(runner, "revise", approve_final=False)
    keep_state = read_state(channel, "keep")

    target, review_id, listing = tighten(channel, runner, baseline=baseline)
    assert "handed:" not in listing
    assert "keep: pending" in listing
    assert "revise: pending" in listing
    new_video(runner, tmp_path, "new")
    assert read_state(channel, "new")["g1_revision"] == target
    assert "new:" not in invoke(runner, "g1", "review")
    refuse(runner, "G1 boundary review", "handoff", "keep")
    refuse(runner, "G1 boundary review", "approve", "revise", "g3", revise_revision)

    with monkeypatch.context() as stage:
        stage.setenv("REEL_IN_STAGE", "1")
        refuse(runner, "inside a Reel stage", "g1", "review", "continue", review_id, "keep")
    invoke(runner, "g1", "review", "hold", review_id, "revise")
    refuse(runner, "G1 boundary review", "approve", "revise", "g3", revise_revision)
    invoke(runner, "g1", "review", "continue", review_id, "keep")
    invoke(runner, "g1", "review", "continue", review_id, "keep")
    invoke(runner, "handoff", "keep")
    assert read_state(channel, "keep")["g1_revision"] == keep_state["g1_revision"]
    assert read_state(channel, "keep")["handoff"]["g3_revision"] == keep_revision
    invoke(runner, "handoff", "handed")
    assert handed.read_bytes() == handed_bytes
    refuse(runner, "held", "g1", "review", "continue", review_id, "revise")
    refuse(runner, "target", "g1", "switch", "revise", baseline, "--return-to", "g3", "--review", review_id)
    refuse(
        runner,
        "g2 or g3",
        "g1",
        "switch",
        "revise",
        target,
        "--return-to",
        "voice-review",
        "--review",
        review_id,
    )
    assert "revise: held" in invoke(runner, "g1", "review")
    invoke(runner, "g1", "switch", "revise", target, "--return-to", "g3", "--review", review_id)
    assert read_state(channel, "revise")["g1_revision"] == target
    assert "voice-review (voice): approved" in invoke(runner, "status", "revise")
    after = gate_revision(runner, "revise", "g3")
    assert after != revise_revision
    refuse(runner, "requested revision", "approve", "revise", "g3", revise_revision)
    invoke(runner, "approve", "revise", "g3", after)
    invoke(runner, "handoff", "revise")
    assert read_state(channel, "keep")["g1_revision"] == baseline
    assert read_state(channel, "keep")["stages"] == keep_state["stages"]
    assert final.read_bytes() == original
    assert handed.read_bytes() == handed_bytes


def test_script_remediation_reopens_both_approvals_without_rebuilding_valid_media(channel, tmp_path):
    manifest, pack, stages = use_final_gate(channel)
    stages[0]["gate"] = "g2"
    del stages[-2]["gate"]
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    approvals = {}
    for gate in ("g2", "g3"):
        invoke(runner, "tick", "rain")
        approvals[gate] = gate_revision(runner, "rain", gate)
        invoke(runner, "approve", "rain", gate, approvals[gate])
    final = channel / "videos/rain/artifacts/finish/final.mp4"
    stamp = final.stat().st_mtime_ns
    target, review_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    invoke(runner, "g1", "review", "hold", review_id, "rain")
    invoke(runner, "g1", "switch", "rain", target, "--return-to", "g2", "--review", review_id)

    state = read_state(channel, "rain")
    assert state["g1_revision"] == target
    assert state["g1_history"][-1]["return_to"] == "g2"
    for gate, previous in approvals.items():
        record = state["gates"][gate]
        assert [entry["revision"] for entry in record["approval_history"]] == [previous]
        assert record.get("approved_revision") is None
        refuse(runner, "approved G3", "handoff", "rain")
        assert f"Waiting for gate {gate!r}" in invoke(runner, "tick", "rain")
        refuse(runner, "requested revision", "approve", "rain", gate, previous)
        invoke(runner, "approve", "rain", gate, gate_revision(runner, "rain", gate))
    invoke(runner, "handoff", "rain")
    assert final.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("committed", [False, True])
def test_tightening_publishes_revision_and_review_together(channel, tmp_path, monkeypatch, committed):
    runner = CliRunner()
    baseline = read_active_g1_revision(channel)
    new_video(runner, tmp_path, "before")
    draft = replacement_positioning(channel)
    (channel / "g1/positioning.yaml").write_text(draft)
    target = sha256(draft.encode()).hexdigest()
    command = ("g1", "approve", target, "--by", "Owner", "--tightens-boundary-from", baseline)
    replace = Path.replace

    def interrupt(path, destination):
        if destination != channel / "g1/active":
            return replace(path, destination)
        if not committed:
            raise PermissionError("Cannot publish tightening")
        replace(path, destination)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        refuse(runner, "Aborted!" if committed else "Cannot publish tightening", *command)
    new_video(runner, tmp_path, "between")
    listing = invoke(runner, "g1", "review")
    if committed:
        assert read_state(channel, "between")["g1_revision"] == target
        assert "before: pending" in listing
        assert "between:" not in listing
        refuse(runner, "baseline", *command)
        assert invoke(runner, "g1", "review") == listing
    else:
        assert read_state(channel, "between")["g1_revision"] == baseline
        assert "No G1 boundary review" in listing
        invoke(runner, *command)
        listing = invoke(runner, "g1", "review")
        assert "before: pending" in listing
        assert "between: pending" in listing
        assert read_active_g1_revision(channel) == target


@pytest.mark.parametrize("missing", ["gate", "pin"])
def test_impossible_hold_leaves_the_decision_pending(channel, tmp_path, missing):
    runner = CliRunner()
    if missing == "pin":
        use_final_gate(channel)
    new_video(runner, tmp_path, "rain")
    if missing == "pin":
        legacy = read_state(channel, "rain")
        del legacy["g1_revision"]
        del legacy["video_id"]
        (channel / "videos/rain/state.json").write_text(dumps(legacy))
    _, review_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    reason = "recorded G1 revision" if missing == "pin" else "g2 or g3"
    refuse(runner, reason, "g1", "review", "hold", review_id, "rain")
    assert "rain: pending" in invoke(runner, "g1", "review")
    invoke(runner, "g1", "review", "continue", review_id, "rain")
    assert "rain: continued" in invoke(runner, "g1", "review")


def test_tightening_refuses_a_link_before_probing_for_video_files(channel, tmp_path):
    runner = CliRunner()
    baseline = read_active_g1_revision(channel)
    new_video(runner, tmp_path, "rain")
    empty = tmp_path / "empty"
    empty.mkdir()
    (channel / "videos/link").symlink_to(empty, target_is_directory=True)
    draft = replacement_positioning(channel)
    (channel / "g1/positioning.yaml").write_text(draft)
    target = sha256(draft.encode()).hexdigest()
    refuse(
        runner,
        "symbolic link",
        "g1",
        "approve",
        target,
        "--by",
        "Owner",
        "--tightens-boundary-from",
        baseline,
    )
    assert read_active_g1_revision(channel) == baseline


def test_external_videos_directory_cannot_receive_decisions_or_handoff(channel, tmp_path):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    finish(runner, "rain")
    _, review_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    videos = channel / "videos"
    external = videos.rename(tmp_path / "external")
    videos.symlink_to(external, target_is_directory=True)
    state = external / "rain/state.json"
    before = state.read_bytes()
    refuse(runner, "outside the channel", "g1", "review", "continue", review_id, "rain")
    refuse(runner, "outside the channel", "handoff", "rain")
    assert state.read_bytes() == before


def test_archived_handoff_does_not_block_a_later_tightening(channel, tmp_path):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "archive")
    finish(runner, "archive")
    new_video(runner, tmp_path, "stay")
    target, review_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    invoke(runner, "g1", "review", "continue", review_id, "archive")
    invoke(runner, "handoff", "archive")
    (channel / "videos/archive").rename(tmp_path / "archived")
    listing = invoke(runner, "g1", "review")
    assert "archive: missing" in listing
    assert "stay: pending" in listing
    invoke(runner, "g1", "review", "continue", review_id, "stay")
    _, _, listing = tighten(channel, runner, baseline=target)
    assert "stay: pending" in listing
    assert "archive:" not in listing


@pytest.mark.parametrize("hand_off_replacement", [False, True])
def test_reusing_an_archived_name_does_not_join_the_old_review(channel, tmp_path, hand_off_replacement):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    finish(runner, "rain")
    new_video(runner, tmp_path, "peer")
    target, review_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    invoke(runner, "g1", "review", "continue", review_id, "rain")
    invoke(runner, "handoff", "rain")
    (channel / "videos/rain").rename(tmp_path / "archived")

    new_video(runner, tmp_path, "rain")
    assert read_state(channel, "rain")["g1_revision"] == target
    ordinary = approve_positioning(channel, runner, replacement_positioning(channel))
    listing = invoke(runner, "g1", "review")
    assert "rain: missing" in listing
    assert "peer: pending" in listing
    for decision in ("hold", "continue"):
        refuse(runner, "not in G1 boundary review", "g1", "review", decision, review_id, "rain")
    refuse(
        runner,
        "not in G1 boundary review",
        "g1",
        "switch",
        "rain",
        target,
        "--return-to",
        "g3",
        "--review",
        review_id,
    )
    finish(runner, "rain")
    if hand_off_replacement:
        invoke(runner, "handoff", "rain")
    refuse(runner, "G1 boundary review", "handoff", "peer")
    invoke(runner, "g1", "review", "continue", review_id, "peer")
    _, _, listing = tighten(channel, runner, baseline=ordinary)
    if hand_off_replacement:
        assert "rain:" not in listing
    else:
        assert "rain: pending" in listing
        refuse(runner, "G1 boundary review", "handoff", "rain")


@pytest.mark.parametrize("handed_off", [True, False])
def test_restored_original_cannot_receive_replacements_decisions(channel, tmp_path, handed_off):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    finish(runner, "rain")
    first, old_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    invoke(runner, "g1", "review", "continue", old_id, "rain")
    if handed_off:
        invoke(runner, "handoff", "rain")
    original = read_state(channel, "rain")
    video = channel / "videos/rain"
    archive = video.rename(tmp_path / "original")
    new_video(runner, tmp_path, "rain")
    _, current_id, _ = tighten(channel, runner, baseline=first)
    replacement = video.rename(tmp_path / "replacement")
    archive.rename(video)

    assert "rain: missing" in invoke(runner, "g1", "review")
    for decision in ("hold", "continue"):
        refuse(runner, "not in G1 boundary review", "g1", "review", decision, current_id, "rain")
    invoke(runner, "handoff", "rain")
    if handed_off:
        assert read_state(channel, "rain") == original
    video.rename(archive)
    replacement.rename(video)
    assert "rain: pending" in invoke(runner, "g1", "review")


@pytest.mark.parametrize("approved", [True, False])
def test_undecided_video_stays_pending_across_absent_tightenings(channel, tmp_path, approved):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain", approve_final=approved)
    first, old_id, _ = tighten(channel, runner, baseline=read_active_g1_revision(channel))
    invoke(runner, "g1", "review", "continue", old_id, "rain")
    second, _, _ = tighten(channel, runner, baseline=first)
    video = channel / "videos/rain"
    archive = video.rename(tmp_path / "archived")
    third, _, _ = tighten(channel, runner, baseline=second)
    latest, review_id, _ = tighten(channel, runner, baseline=third)
    archive.rename(video)
    assert "rain: pending" in invoke(runner, "g1", "review")
    action = ("handoff", "rain") if approved else ("approve", "rain", "g3", revision)
    refuse(runner, "G1 boundary review", *action)
    invoke(runner, "g1", "review", "continue", review_id, "rain")
    assert "rain: continued" in invoke(runner, "g1", "review")
    video.rename(archive)
    tighten(channel, runner, baseline=latest)
    archive.rename(video)
    assert "rain:" not in invoke(runner, "g1", "review")
    invoke(runner, *action)


def test_restored_hold_requires_latest_review_and_pins_target_until_approval(channel, tmp_path):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    finish(runner, "rain")
    baseline = read_active_g1_revision(channel)
    first, old_id, _ = tighten(channel, runner, baseline=baseline)
    invoke(runner, "g1", "review", "hold", old_id, "rain")
    video = channel / "videos/rain"
    archive = tmp_path / "archived"
    video.rename(archive)
    latest, current_id, _ = tighten(channel, runner, baseline=first)
    archive.rename(video)
    assert "rain: held" in invoke(runner, "g1", "review")
    refuse(runner, "G1 boundary review", "handoff", "rain")
    refuse(runner, "already held", "g1", "review", "continue", current_id, "rain")
    switch = ["g1", "switch", "rain"]
    args = ["--return-to", "g3", "--review", current_id]
    refuse(runner, "target revision", *switch, first, *args)
    invoke(runner, *switch, latest, *args)
    assert "rain: revised" in invoke(runner, "g1", "review")
    refuse(runner, "approve g3", *switch, baseline, "--return-to", "g3")
    assert read_state(channel, "rain")["g1_revision"] == latest
    invoke(runner, "approve", "rain", "g3", gate_revision(runner, "rain", "g3"))
    invoke(runner, "handoff", "rain")


def test_overlapping_remediation_keeps_earliest_gate_until_reapproved(channel, tmp_path, monkeypatch):
    manifest, pack, stages = use_final_gate(channel)
    stages[0]["gate"] = "g2"
    del stages[-2]["gate"]
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    invoke(runner, "tick", "rain")
    invoke(runner, "approve", "rain", "g2", gate_revision(runner, "rain", "g2"))
    baseline = read_active_g1_revision(channel)
    first, review_id, _ = tighten(channel, runner, baseline=baseline)
    invoke(runner, "g1", "review", "hold", review_id, "rain")
    invoke(runner, "g1", "switch", "rain", first, "--return-to", "g2", "--review", review_id)
    before = read_state(channel, "rain")
    launch = checks_module.Popen
    declare_check(channel, "channel.yaml", "check-script", "script", ["true"])

    def tighten_during_reapproval(*args, **kwargs):
        nonlocal target, review_id
        target, review_id, _ = tighten(channel, runner, baseline=first)
        return launch(*args, **kwargs)

    target = None
    with monkeypatch.context() as racing:
        racing.setattr(checks_module, "Popen", tighten_during_reapproval)
        refuse(runner, "G1 boundary review", "approve", "rain", "g2", gate_revision(runner, "rain", "g2"))
    assert read_state(channel, "rain") == before
    invoke(runner, "g1", "review", "hold", review_id, "rain")
    invoke(runner, "g1", "switch", "rain", target, "--return-to", "g3", "--review", review_id)
    state = read_state(channel, "rain")
    assert state["g1_revision"] == target
    assert state["g1_history"][-1]["return_to"] == "g2"
    switch = ["g1", "switch", "rain", baseline, "--return-to", "g2"]
    refuse(runner, "approve g2", *switch)
    invoke(runner, "approve", "rain", "g2", gate_revision(runner, "rain", "g2"))
    invoke(runner, *switch)
    assert read_state(channel, "rain")["g1_revision"] == baseline


def use_collection_gate(channel):
    manifest, pack, stages = use_final_gate(channel)
    voice = manifest.parent / "voice.txt"
    voice.write_text("original")
    stages[-2]["uses"] = ["voice.txt"]
    stages[-1]["needs"] = []
    stages[-1]["needs_collections"] = ["clip"]
    stages[1:1] = [
        {
            "id": "plan",
            "executor": "command",
            "command": ["sh", "-c", """echo '[{"id":"a","data":{}}]' > "$REEL_STAGING/list.json" """],
            "needs": ["script"],
            "produces": {"scenes": {"path": "list.json"}},
        },
        {
            "id": "render",
            "executor": "command",
            "command": ["sh", "-c", 'echo clip > "$REEL_STAGING/clip.txt"'],
            "foreach": {"artifact": "scenes", "format": "json"},
            "produces": {"clip": {"path": "clip.txt"}},
            "gate": "clips",
        },
    ]
    manifest.write_text(yaml.safe_dump(pack, sort_keys=False))
    return voice


def test_stale_independent_gate_preserves_only_current_approved_collection(channel, tmp_path):
    voice = use_collection_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    for gate in ("voice-review", "clips", "g3"):
        invoke(runner, "tick", "rain")
        invoke(runner, "approve", "rain", gate, gate_revision(runner, "rain", gate))
    voice.write_text("changed")
    assert "clips (render): approved" in invoke(runner, "status", "rain")
    invoke(runner, "handoff", "rain")
    [clip] = (channel / "videos/rain/artifacts/render").rglob("clip.txt")
    clip.write_text("changed")
    status = invoke(runner, "status", "rain")
    assert "clips (render): upcoming" in status
    assert "g3 (finish): approved" not in status


def test_handoff_uses_current_g3_even_if_an_independent_gate_is_stale(channel, tmp_path):
    manifest, pack, stages = use_final_gate(channel)
    stages[-1]["needs"] = ["script"]
    stages[-2]["uses"] = ["voice.txt"]
    voice = manifest.parent / "voice.txt"
    voice.write_text("original")
    manifest.write_text(yaml.safe_dump(pack, sort_keys=False))
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain")
    voice.write_text("changed")
    status = invoke(runner, "status", "rain")
    assert "voice-review (voice): approved" not in status
    assert "g3 (finish): approved" in status
    invoke(runner, "handoff", "rain")
    assert read_state(channel, "rain")["handoff"]["g3_revision"] == revision


def test_open_tightening_survives_ordinary_reactivation(channel, tmp_path):
    runner = CliRunner()
    original = (channel / "g1/positioning.yaml").read_text()
    first = read_active_g1_revision(channel)
    new_video(runner, tmp_path, "pending")
    second, review_id, _ = tighten(channel, runner, baseline=first)
    ordinary = approve_positioning(channel, runner, original)
    assert ordinary == first
    assert review_id in invoke(runner, "g1", "review")

    draft = replacement_positioning(channel)
    (channel / "g1/positioning.yaml").write_text(draft)
    target = sha256(draft.encode()).hexdigest()
    refuse(runner, "baseline", "g1", "approve", target, "--by", "Owner", "--tightens-boundary-from", second)
    refuse(runner, "still open", "g1", "approve", target, "--by", "Owner", "--tightens-boundary-from", first)
    invoke(runner, "g1", "review", "continue", review_id, "pending")
    _, new_id, _ = tighten(channel, runner, baseline=first, dossier=draft)
    assert new_id != review_id
    refuse(runner, "current boundary review", "g1", "review", "continue", review_id, "pending")


def waiting_legacy_gate(channel, tmp_path, runner, gate):
    use_collection_gate(channel)
    new_video(runner, tmp_path, "rain")
    for current in ("voice-review", "clips", "g3"):
        invoke(runner, "tick", "rain")
        revision = gate_revision(runner, "rain", current)
        if current == gate:
            return revision, remove_video_id(channel)
        invoke(runner, "approve", "rain", current, revision)
    pytest.fail(f"Gate {gate} was not reached")


@pytest.mark.parametrize("gate", ["g3", "clips"])
def test_refused_waiting_approval_keeps_legacy_state_unchanged(channel, tmp_path, gate):
    runner = CliRunner()
    revision, path = waiting_legacy_gate(channel, tmp_path, runner, gate)
    before = path.read_bytes()
    approve = ("approve", "rain", gate)
    refuse(runner, "requested revision", *approve, "0" * 64)
    assert path.read_bytes() == before
    refuse(runner, "no review issues", *approve, revision, "--accept-defects", "--reason", "Checked")
    assert path.read_bytes() == before
    invoke(runner, "reject", "rain", gate, revision, "--note", "Revise")
    assert "video_id" not in read_state(channel, "rain")


def test_invalid_retry_does_not_retire_rejection_or_assign_id(channel, tmp_path):
    runner = CliRunner()
    revision, path = waiting_legacy_gate(channel, tmp_path, runner, "g3")
    invoke(runner, "reject", "rain", "g3", revision, "--note", "Revise")
    manifest = channel / "packs/demo/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    del pack["pipelines"]["text"]["stages"][-1]["gate"]
    manifest.write_text(yaml.safe_dump(pack))
    before = path.read_bytes()
    assert loads(before)["gates"]["g3"]["rejection_pending"]
    refuse(runner, "Unknown foreach stage", "tick", "rain", "--retry-item", "unknown[example]")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("gate", "artifact", "cached"),
    [("g3", "final", False), ("clips", "clip", False), ("clips", "clip", True)],
)
def test_legacy_approval_blocked_by_tightening(channel, tmp_path, monkeypatch, gate, artifact, cached):
    runner = CliRunner()
    if cached:
        declare_check(channel, "channel.yaml", "check-output", artifact, ["true"])
    revision, _ = waiting_legacy_gate(channel, tmp_path, runner, gate)
    before = read_state(channel, "rain")
    if not cached:
        declare_check(channel, "channel.yaml", "check-output", artifact, ["true"])
    baseline = read_active_g1_revision(channel)
    owner, method = checks_module, "Popen"
    if cached:
        owner, method = checks_module.StageChecks, "verify_current_passes"
    check = getattr(owner, method)
    published = None

    def tighten_during_check(*args, **kwargs):
        nonlocal published
        monkeypatch.setattr(owner, method, check)
        published = read_state(channel, "rain")
        assert published == {**before, "video_id": published["video_id"]}
        _, _, listing = tighten(channel, runner, baseline=baseline)
        assert "rain: pending" in listing
        return check(*args, **kwargs)

    monkeypatch.setattr(owner, method, tighten_during_check)
    refuse(runner, "G1 boundary review", "approve", "rain", gate, revision)
    assert read_state(channel, "rain") == published
    assert "rain: pending" in invoke(runner, "g1", "review")


def test_tightening_between_checks_and_approval_commit_blocks_approval(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    use_final_gate(channel)
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain", approve_final=False)
    baseline = read_active_g1_revision(channel)
    original_check = video_module.check_reviewed_artifacts

    def apply_after_check(*args, **kwargs):
        hashes = original_check(*args, **kwargs)
        _, _, listing = tighten(channel, runner, baseline=baseline)
        assert "rain: pending" in listing
        return hashes

    with monkeypatch.context() as racing:
        racing.setattr(video_module, "check_reviewed_artifacts", apply_after_check)
        refuse(runner, "G1 boundary review", "approve", "rain", "g3", revision)
    assert read_state(channel, "rain")["gates"].get("g3", {}).get("approved_revision") is None


@pytest.mark.parametrize("media", ["missing", "symlink", "hardlink"])
def test_invalid_final_media_does_not_assign_legacy_id(channel, tmp_path, media):
    use_final_gate(channel)
    runner = CliRunner()
    new_video(runner, tmp_path, "rain")
    finish(runner, "rain")
    state = remove_video_id(channel)
    before = state.read_bytes()
    final = state.parent / "artifacts/finish/final.mp4"
    external = final.rename(tmp_path / "final.mp4")
    reason = "Final media is missing"
    if media == "symlink":
        final.symlink_to(external)
        reason = "symbolic link"
    elif media == "hardlink":
        final.hardlink_to(external)
        reason = "independent file"
    refuse(runner, reason, "handoff", "rain")
    assert state.read_bytes() == before


def test_tightening_after_final_inspection_blocks_handoff(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    use_final_gate(channel)
    new_video(runner, tmp_path, "rain")
    revision = finish(runner, "rain")
    remove_video_id(channel)
    baseline = read_active_g1_revision(channel)
    inspect = video_module.inspect_pipeline

    def tighten_after_inspection(*args, **kwargs):
        status = inspect(*args, **kwargs)
        _, _, listing = tighten(channel, runner, baseline=baseline)
        assert "rain: pending" in listing
        return status

    with monkeypatch.context() as racing:
        racing.setattr(video_module, "inspect_pipeline", tighten_after_inspection)
        refuse(runner, "G1 boundary review", "handoff", "rain")
    state = read_state(channel, "rain")
    assert "handoff" not in state
    assert state["gates"]["g3"]["approved_revision"] == revision
    assert "rain: pending" in invoke(runner, "g1", "review")


@pytest.mark.parametrize("timing", ["before", "during"])
def test_tightening_enrolls_legacy_video_without_interrupting_tick(channel, tmp_path, monkeypatch, timing):
    runner = CliRunner()
    use_final_gate(channel)
    new_video(runner, tmp_path, "rain")
    remove_video_id(channel)
    baseline = read_active_g1_revision(channel)
    dispatch = video_module.run_command_process

    def enroll():
        _, _, listing = tighten(channel, runner, baseline=baseline)
        assert "rain: pending" in listing
        return read_state(channel, "rain")["video_id"]

    enrolled = enroll() if timing == "before" else None

    def run_command(*args, **kwargs):
        nonlocal enrolled
        if enrolled is None:
            enrolled = enroll()
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(video_module, "run_command_process", run_command)
    invoke(runner, "tick", "rain")
    assert read_state(channel, "rain")["video_id"] == enrolled
    revision = gate_revision(runner, "rain", "voice-review")
    refuse(runner, "G1 boundary review", "approve", "rain", "voice-review", revision)
    assert (channel / "videos/rain/artifacts/voice/voice[1].wav").read_bytes() == b"original"


@pytest.mark.parametrize("published", ["id", "handoff", "missing", "invalid", "linked", "deleted", "pending"])
def test_busy_legacy_scan_uses_latest_verified_state(channel, tmp_path, monkeypatch, published):
    runner = CliRunner()
    use_final_gate(channel)
    new_video(runner, tmp_path, "rain")
    baseline = read_active_g1_revision(channel)
    if published == "handoff":
        finish(runner, "rain")
        invoke(runner, "handoff", "rain")
    if published == "pending":
        baseline, _, _ = tighten(channel, runner, baseline=baseline)
    path = channel / "videos/rain/state.json"
    current = path.read_bytes()
    legacy = loads(current)
    del legacy["video_id"]
    legacy.pop("handoff", None)
    path.write_text(dumps(legacy))
    draft = replacement_positioning(channel)
    (channel / "g1/positioning.yaml").write_text(draft)
    target = sha256(draft.encode()).hexdigest()
    args = ("g1", "approve", target, "--by", "Owner", "--tightens-boundary-from", baseline)
    active = channel / "g1/active"
    before = active.read_bytes()
    read = Path.read_bytes

    def publish_after_read(file):
        data = read(file)
        if file == path:
            monkeypatch.setattr(Path, "read_bytes", read)
            if published == "invalid":
                path.write_text("{")
            elif published == "linked":
                path.symlink_to(path.rename(tmp_path / "outside.json"))
            elif published == "deleted":
                path.unlink()
            elif published != "missing":
                path.write_bytes(current)
        return data

    errors = {
        "missing": "already running",
        "invalid": "Invalid state",
        "linked": "independent file",
        "deleted": "state.json",
        "pending": "still open",
    }
    with video_module.lock_video(path.parent):
        monkeypatch.setattr(Path, "read_bytes", publish_after_read)
        if published in errors:
            refuse(runner, errors[published], *args)
            assert active.read_bytes() == before
        else:
            listing = invoke(runner, *args)
            assert path.read_bytes() == current
            if published == "handoff":
                assert "rain:" not in listing
            else:
                assert "rain: pending" in listing
                assert "rain: pending" in invoke(runner, "g1", "review")


def test_busy_video_does_not_stop_tightening_and_batch_can_resume(channel, tmp_path):
    runner = CliRunner()
    initial = read_active_g1_revision(channel)
    for name in ("first", "busy"):
        new_video(runner, tmp_path, name)

    with video_module.lock_video(channel / "videos/busy"):
        _, review_id, _ = tighten(channel, runner, baseline=initial)
        refuse(runner, "already running", "g1", "review", "continue", review_id, "first", "busy")
        status = invoke(runner, "g1", "review")
        assert "first: continued" in status
        assert "busy: pending" in status
    invoke(runner, "g1", "review", "continue", review_id, "first", "busy")
    assert "busy: continued" in invoke(runner, "g1", "review")


def test_held_video_already_pinned_to_target_still_reopens_g3(channel, tmp_path):
    runner = CliRunner()
    use_final_gate(channel)
    target_dossier = replacement_positioning(channel)
    target = approve_positioning(channel, runner, target_dossier)
    new_video(runner, tmp_path, "rain")
    approved = finish(runner, "rain")
    baseline = approve_positioning(channel, runner, replacement_positioning(channel))
    _, review_id, _ = tighten(channel, runner, baseline=baseline, dossier=target_dossier)

    invoke(runner, "g1", "review", "hold", review_id, "rain")
    invoke(runner, "g1", "switch", "rain", target, "--return-to", "g3")
    refuse(runner, "G1 boundary review", "handoff", "rain")
    invoke(runner, "g1", "switch", "rain", target, "--return-to", "g3", "--review", review_id)
    assert not read_state(channel, "rain").get("g1_history")
    reopened = gate_revision(runner, "rain", "g3")
    assert reopened != approved
    invoke(runner, "approve", "rain", "g3", reopened)
    invoke(runner, "handoff", "rain")
