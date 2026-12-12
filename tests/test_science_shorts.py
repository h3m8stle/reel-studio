import json
import sys
from hashlib import sha256
from pathlib import Path
from subprocess import run

import pytest
from click.testing import CliRunner

from reel import gates
from reel.agents import AGENT_ADAPTERS
from reel.cli import main


@pytest.fixture
def short_extension(channel, short_video):
    runner, adapter = short_video
    video = channel / "videos/cold-glass"
    pack = channel / "packs/science-shorts"
    manifest = pack / "pack.yaml"
    original_pack = manifest.read_text()
    result = runner.invoke(main, ["tick", "cold-glass"])
    assert result.exit_code == 0, result.output
    gate = runner.invoke(main, ["gate", "show", "cold-glass", "g2", "--no-content"])
    assert gate.exit_code == 0, gate.output
    revision = next(line.split()[-1] for line in gate.output.splitlines() if line.startswith("Revision: "))
    # The video must use its pinned approval, not the channel's active pointer.
    (channel / "g1/active").unlink()
    # Seed the already-approved fixture without calling the approval command.
    state = json.loads((video / "state.json").read_bytes())
    state["gates"]["g2"]["approved_revision"] = revision
    (video / "state.json").write_text(json.dumps(state) + "\n")
    (pack / "after_g2.py").write_text(
        "import os, sys\nfrom pathlib import Path\n"
        'work = Path(os.environ["REEL_STAGING"])\n'
        'if sys.argv[1] == "plan":\n'
        '    (work / "scenes.json").write_text(\'[{"id":"example","data":{}}]\')\n'
        'elif sys.argv[1] == "style":\n'
        '    (work / "board.txt").write_text("Style board\\n")\n'
        "else:\n"
        '    raise RuntimeError("Rendering ran before style approval")\n'
    )
    python = json.dumps(sys.executable)
    extension = f"""\
      - id: plan
        executor: command
        command: [{python}, after_g2.py, plan]
        uses: [after_g2.py]
        needs: [script]
        produces:
          scene-list: {{path: scenes.json}}
      - id: style
        executor: command
        command: [{python}, after_g2.py, style]
        uses: [after_g2.py]
        needs: [scene-list]
        gate: style
        produces:
          board: {{path: board.txt}}
      - id: scene
        executor: command
        command: [{python}, after_g2.py, scene]
        uses: [after_g2.py]
        needs: [board]
        foreach: {{artifact: scene-list, format: json}}
        produces:
          clip: {{path: clip.mp4, media: true}}
"""
    assert original_pack.count("\nchecks:\n") == 1
    extended_pack = original_pack.replace("\nchecks:\n", "\n" + extension + "\nchecks:\n")
    manifest.write_text(extended_pack)
    return runner, adapter, video, manifest, original_pack, extended_pack, revision


def video_snapshot(video):
    return {
        path.relative_to(video): sha256(path.read_bytes()).hexdigest()
        for path in video.rglob("*")
        if path.is_file() and ".staging" not in path.relative_to(video).parts
    }


def test_upgrade_approved_short_and_roll_back_before_running_new_stages(short_extension):
    runner, adapter, video, manifest, original_pack, extended_pack, revision = short_extension
    snapshot = video_snapshot(video)
    state_path = video / "state.json"
    before = json.loads(state_path.read_bytes())
    assert before["schema_version"] == 1
    assert before["g1_revision"]
    assert before["gates"]["g2"]["approved_revision"] == revision
    calls = adapter.calls.copy()

    blocked = runner.invoke(main, ["tick", video.name])
    assert blocked.exit_code == 1, blocked.output
    assert "do not match this video's recorded state" in blocked.output

    result = runner.invoke(main, ["upgrade", video.name])
    assert result.exit_code == 0, result.output
    assert "/artifacts/scene/items/" in (video / ".gitignore").read_text().splitlines()
    state = json.loads(state_path.read_bytes())
    assert state["schema_version"] == 2
    assert state["stages"]["scene"]["active_items"] == []
    assert state["check_results"] == before["check_results"]

    upgraded = video_snapshot(video)
    refused = runner.invoke(main, ["upgrade", video.name, "--rollback"])
    assert refused.exit_code == 1, refused.output
    assert "Restore the original pack" in refused.output
    assert video_snapshot(video) == upgraded

    manifest.write_text(original_pack)
    rolled_back = runner.invoke(main, ["upgrade", video.name, "--rollback"])
    assert rolled_back.exit_code == 0, rolled_back.output
    assert video_snapshot(video) == snapshot
    status = runner.invoke(main, ["status", video.name])
    assert "g2 (script): approved" in status.output
    assert "Cannot inspect" not in status.output

    manifest.write_text(extended_pack)
    for args in (["upgrade", video.name], ["check"], ["tick", video.name]):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    status = runner.invoke(main, ["status", video.name])
    assert status.exit_code == 0, status.output
    for stage in ("sources", "script", "review-script"):
        assert f"{stage}: complete" in status.output
    assert "stale" not in status.output
    assert "style (style): waiting" in status.output
    assert "scene: waiting" in status.output
    assert not (video / "artifacts/scene").exists()
    assert adapter.calls == calls
    g2 = runner.invoke(main, ["gate", "show", video.name, "g2", "--no-content"])
    assert g2.exit_code == 0, g2.output
    assert "g2 (script): approved" in g2.output
    assert f"Revision: {revision}" in g2.output
    after = json.loads(state_path.read_bytes())
    assert after["g1_revision"] == before["g1_revision"]
    assert after["gates"]["g2"] == before["gates"]["g2"]
    assert {stage: after["stages"][stage] for stage in before["stages"]} == before["stages"]
    current = video_snapshot(video)
    assert all(
        current[path] == digest
        for path, digest in snapshot.items()
        if path.name not in {"state.json", ".gitignore"}
    )

    manifest.write_text(original_pack)
    refused = runner.invoke(main, ["upgrade", video.name, "--rollback"])
    assert refused.exit_code == 1, refused.output
    assert "snapshot" in refused.output
    assert video_snapshot(video) == current


def test_refused_commands_preserve_exact_legacy_upgrade_rollback(short_extension):
    runner, _, video, manifest, original_pack, _, revision = short_extension
    state = video / "state.json"
    ignore = video / ".gitignore"
    legacy = json.loads(state.read_bytes())
    del legacy["video_id"]
    state.write_bytes(json.dumps(legacy, indent=4).encode() + b"\n\n")
    original = state.read_bytes(), ignore.read_bytes()
    upgraded = runner.invoke(main, ["upgrade", video.name])
    assert upgraded.exit_code == 0, upgraded.output
    prepared = state.read_bytes(), ignore.read_bytes()
    assert "video_id" not in json.loads(prepared[0])
    backup = video / ".staging/v1-upgrade"
    saved = video_snapshot(backup)

    for command, reason in (
        (["approve", video.name, "g2", revision], "not the gate waiting for review"),
        (["tick", video.name, "--retry-item", "scene"], "Expected --retry-item"),
        (["tick", video.name, "--retry-item", "scene[../bad]"], "Expected --retry-item"),
        (["tick", video.name, "--retry-item", "script[example]"], "Unknown foreach stage"),
    ):
        refused = runner.invoke(main, command)
        assert refused.exit_code == 1, refused.output
        assert reason in refused.output
        assert (state.read_bytes(), ignore.read_bytes()) == prepared
        assert video_snapshot(backup) == saved

    manifest.write_text(original_pack)
    restored = runner.invoke(main, ["upgrade", video.name, "--rollback"])
    assert restored.exit_code == 0, restored.output
    assert (state.read_bytes(), ignore.read_bytes()) == original


def test_upgrade_rejects_changed_review_without_promotion(short_extension):
    runner, _, video, *_ = short_extension
    (video / "artifacts/review-script/review.json").write_text('{"defects": []}\n\n')
    snapshot = video_snapshot(video)
    failed = runner.invoke(main, ["upgrade", video.name])
    assert failed.exit_code == 1, failed.output
    assert "review-script" in failed.output
    assert video_snapshot(video) == snapshot


def test_upgrade_rejects_channel_config_outside_the_channel(short_extension, channel, tmp_path):
    runner, _, video, *_ = short_extension
    config = channel / "channel.yaml"
    outside = tmp_path / "outside.yaml"
    config.rename(outside)
    config.symlink_to(outside)
    snapshot = video_snapshot(video)
    failed = runner.invoke(main, ["upgrade", video.name])
    assert failed.exit_code == 1, failed.output
    assert "outside the channel" in failed.output
    assert "channel.yaml" in failed.output
    assert video_snapshot(video) == snapshot
    assert not (video / ".staging/v1-upgrade").exists()


@pytest.mark.parametrize("tracked", [False, True], ids=["negated-ignore", "tracked-backup"])
def test_upgrade_requires_git_to_ignore_the_backup(short_extension, tracked):
    runner, _, video, *_ = short_extension
    backup = video / ".staging/v1-upgrade"
    if tracked:
        state = backup / "original/state.json"
        state.parent.mkdir(parents=True)
        state.write_text("{}\n")
        run(["git", "add", "-f", "--", str(state)], cwd=video, shell=False, check=True)
        state.unlink()
        state.parent.rmdir()
        backup.rmdir()
    else:
        (video / ".gitignore").write_text("/.staging/\n!/.staging/\n")
    snapshot = video_snapshot(video)
    failed = runner.invoke(main, ["upgrade", video.name])
    assert failed.exit_code == 1, failed.output
    assert "Git must ignore" in failed.output
    assert video_snapshot(video) == snapshot
    assert not backup.exists()


def test_rollback_preserves_user_ignore_edits(short_extension):
    runner, _, video, manifest, original_pack, *_ = short_extension
    upgraded = runner.invoke(main, ["upgrade", video.name])
    assert upgraded.exit_code == 0, upgraded.output
    manifest.write_text(original_pack)
    ignore = video / ".gitignore"
    ignore.write_text(ignore.read_text() + "# Local edit\n")
    snapshot = video_snapshot(video)
    failed = runner.invoke(main, ["upgrade", video.name, "--rollback"])
    assert failed.exit_code == 1, failed.output
    assert "snapshot" in failed.output
    assert video_snapshot(video) == snapshot


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("rollback", [False, True], ids=["upgrade", "rollback"])
def test_upgrade_restores_ignore_if_state_promotion_fails(short_extension, monkeypatch, rollback, legacy):
    runner, _, video, manifest, original_pack, _, revision = short_extension
    if legacy:
        state = video / "state.json"
        raw = json.loads(state.read_bytes())
        del raw["video_id"]
        state.write_bytes(json.dumps(raw, indent=4).encode() + b"\n\n")
    original = video_snapshot(video)
    args = ["upgrade", video.name]
    prepared = "upgraded"
    if rollback:
        upgraded = runner.invoke(main, args)
        assert upgraded.exit_code == 0, upgraded.output
        manifest.write_text(original_pack)
        args.append("--rollback")
        prepared = "original"
    snapshot = video_snapshot(video)
    replace = Path.replace

    def fail_state_replace(source, target):
        if target == video / "state.json":
            raise OSError("simulated state promotion failure")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_state_replace)
        failed = runner.invoke(main, args)
        assert failed.exit_code == 1, failed.output
        assert "simulated state promotion failure" in failed.output
        assert video_snapshot(video) == snapshot

        # Model a process dying after publishing ignore rules but before replacing state.
        prepared_ignore = video / ".staging/v1-upgrade" / prepared / ".gitignore"
        (video / ".gitignore").write_bytes(prepared_ignore.read_bytes())
        interrupted = runner.invoke(main, args)
        assert interrupted.exit_code == 1, interrupted.output
        assert "simulated state promotion failure" in interrupted.output
        assert video_snapshot(video) == snapshot

    backup = video / ".staging/v1-upgrade"
    saved = video_snapshot(backup)
    for action in (["tick", video.name], ["approve", video.name, "g2", revision], ["handoff", video.name]):
        mismatch = runner.invoke(main, action)
        assert mismatch.exit_code == 1, mismatch.output
        assert "do not match this video's recorded state" in mismatch.output
        assert video_snapshot(video) == snapshot
        assert video_snapshot(backup) == saved

    expected = video_snapshot(backup / prepared)
    retried = runner.invoke(main, args)
    assert retried.exit_code == 0, retried.output
    promoted = video_snapshot(video)
    assert expected.items() <= promoted.items()
    if not rollback:
        manifest.write_text(original_pack)
        restored = runner.invoke(main, ["upgrade", video.name, "--rollback"])
        assert restored.exit_code == 0, restored.output
    assert video_snapshot(video) == original


SCRIPT = """\
## Narration
A cold glass can collect water from the air. [C1]

## Sources
- [C1] [Condensation](https://example.org/condensation) — Cold glass section
"""


class ShortAdapter:
    def __init__(self):
        self.calls = []
        self.script = SCRIPT

    def run(self, model, prompt, work, log, lock_fd):
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        stage = context["stage"]
        self.calls.append((stage, model))
        match stage:
            case "sources":
                (work / "research.md").write_text("Research: https://example.org/condensation\n")
            case "script":
                assert "example.org" in Path(context["inputs"]["research"]).read_text()
                (work / "script.md").write_text(self.script)
            case "review-script":
                assert Path(context["inputs"]["script"]).read_text() == self.script
                (work / "review.json").write_text('{"defects": []}\n')
            case _:
                raise AssertionError(f"Unexpected stage: {stage}")
        return 0


@pytest.fixture
def short_video(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    adapter = ShortAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)

    brief = tmp_path / "brief.md"
    brief.write_text("Why does a cold glass get wet on the outside?\n")
    for args in (
        ["pack", "add", "science-shorts"],
        ["check"],
        ["new", "cold-glass", "--pipeline", "science-shorts.short", "--brief", str(brief)],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
    return runner, adapter


def test_science_short_stops_at_g2_with_a_sourced_script_and_independent_review(channel, short_video):
    runner, adapter = short_video

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script"]
    assert adapter.calls[1][1] != adapter.calls[2][1]

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert gate.exit_code == 0, gate.output
    assert "g2 (script): waiting" in gate.output
    assert SCRIPT.strip() in gate.output
    paths_only = runner.invoke(main, ["gate", "show", "cold-glass", "--no-content"])
    assert paths_only.exit_code == 0, paths_only.output
    assert "artifacts/script/script.md" in paths_only.output
    assert SCRIPT.strip() not in paths_only.output
    assert "Cross-review: clear" in gate.output
    assert (channel / "videos/cold-glass/artifacts/review-script/review.json").is_file()


def test_gate_show_preserves_spaces_and_escapes_control_characters(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.replace("cold glass", "cold\u00a0glass\x1b[31m")
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert gate.exit_code == 0, gate.output
    assert "cold\u00a0glass\\x1b[31m" in gate.output
    assert "\x1b" not in gate.output


def test_gate_show_can_display_a_long_verified_script(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.rstrip() + " " + "Long source note. " * 2048 + "End of note.\n"
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0

    preview = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert preview.exit_code == 0, preview.output
    assert "exceeds 32 KiB" in preview.output
    assert "--full-content" in preview.output
    assert "End of note." not in preview.output

    full = runner.invoke(main, ["gate", "show", "cold-glass", "--full-content"])
    assert full.exit_code == 0, full.output
    assert adapter.script in full.output
    revision_line = next(line for line in preview.output.splitlines() if line.startswith("Revision: "))
    assert revision_line in full.output


def test_gate_show_reports_revision_when_a_hard_link_prevents_preview(channel, short_video):
    runner, _ = short_video
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0
    script = channel / "videos/cold-glass/artifacts/script/script.md"
    script.with_name("script-link.md").hardlink_to(script)

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert gate.exit_code == 0, gate.output
    assert "g2 (script): waiting" in gate.output
    assert "must be an independent file" in gate.output
    assert SCRIPT.strip() not in gate.output
    paths_only = runner.invoke(main, ["gate", "show", "cold-glass", "--no-content"])
    revision_line = next(line for line in paths_only.output.splitlines() if line.startswith("Revision: "))
    assert revision_line in gate.output


def test_gate_show_withholds_full_content_when_the_script_changes_during_read(short_video, monkeypatch):
    runner, _ = short_video
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0
    paths_only = runner.invoke(main, ["gate", "show", "cold-glass", "--no-content"])
    revision_line = next(line for line in paths_only.output.splitlines() if line.startswith("Revision: "))
    open_artifact = gates.open_artifact_nofollow

    def open_changed_script(root, relative):
        (root / relative).write_text("Changed since inspection.\n" * 2048)
        return open_artifact(root, relative)

    monkeypatch.setattr(gates, "open_artifact_nofollow", open_changed_script)
    full = runner.invoke(main, ["gate", "show", "cold-glass", "--full-content"])
    assert full.exit_code == 0, full.output
    assert revision_line in full.output
    assert "Artifact changed while reading the gate" in full.output
    assert "Changed since inspection." not in full.output


@pytest.mark.parametrize(
    ("script", "error"),
    [
        (SCRIPT.replace("[C1]\n\n", "[C1]\nA second claim. [C1]\n\n"), "Repeated narration claim IDs: C1."),
        (SCRIPT.replace("example.org", "example.org:abc"), "Source for C1 has an invalid HTTP(S) URL."),
        (SCRIPT.replace("example.org", "example.org:65536"), "Source for C1 has an invalid HTTP(S) URL."),
        (
            SCRIPT.replace("[C1]\n\n", "[C1]\nIt condenses 100 grams of water per second.\n\n"),
            "Numeric claim without a claim ID on narration line 2.",
        ),
        (
            SCRIPT.replace("[C1]\n\n", "[C1] It condenses 100 grams of water per second.\n\n"),
            "Numeric claim without a claim ID on narration line 1.",
        ),
        (
            SCRIPT.replace("[C1]\n\n", "It forms 100 droplets. The glass feels cold. [C1]\n\n"),
            "Numeric claim without a claim ID on narration line 1.",
        ),
    ],
)
def test_science_short_rejects_invalid_citations_before_promoting(channel, short_video, script, error):
    runner, adapter = short_video
    adapter.script = script

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 1, tick.output
    assert error in tick.output
    assert not (channel / "videos/cold-glass/artifacts/script/script.md").exists()


def test_science_short_accepts_a_marked_decimal_claim(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.replace(
        "A cold glass can collect water from the air.", "The glass collected 0.5 mL."
    )

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output


def test_science_short_allows_more_than_one_source_for_a_claim(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT + "- [C1] [Water vapor](https://example.org/vapor) — Water cycle section\n"

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output


def test_science_short_requires_a_source_for_each_claim_before_promoting_the_script(channel, short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.replace("[C1]\n\n## Sources", "[C1] [C2]\n\n## Sources")

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 1, tick.output
    assert "Missing sources for C2." in tick.output
    assert not (channel / "videos/cold-glass/artifacts/script/script.md").exists()
    assert runner.invoke(main, ["gate", "show", "cold-glass"]).exit_code == 1
    assert [stage for stage, _ in adapter.calls] == ["sources", "script"]

    adapter.script = SCRIPT
    retry = runner.invoke(main, ["tick", "cold-glass"])
    assert retry.exit_code == 0, retry.output
    assert "Waiting for gate 'g2'" in retry.output
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "script", "review-script"]


@pytest.mark.parametrize(
    ("edited_script", "error"),
    [
        (SCRIPT.replace("[C1]\n\n## Sources", "[C1] [C2]\n\n## Sources"), "Missing sources for C2."),
        (
            SCRIPT.replace("[C1]\n\n", "[C1]\nIt condenses 100 grams of water per second.\n\n"),
            "Numeric claim without a claim ID on narration line 2.",
        ),
    ],
)
def test_science_short_rechecks_citations_when_the_owner_edits_the_script(
    channel, short_video, edited_script, error
):
    runner, adapter = short_video
    first_tick = runner.invoke(main, ["tick", "cold-glass"])
    assert first_tick.exit_code == 0, first_tick.output

    adapter.script = edited_script
    (channel / "videos/cold-glass/artifacts/script/script.md").write_text(adapter.script)
    reviewed = runner.invoke(main, ["tick", "cold-glass"])
    assert reviewed.exit_code == 0, reviewed.output
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script", "review-script"]

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    revision = next(
        line.removeprefix("Revision: ") for line in gate.output.splitlines() if line.startswith("Revision: ")
    )
    approve = runner.invoke(main, ["approve", "cold-glass", "g2", revision])
    assert approve.exit_code == 1, approve.output
    assert error in approve.output
    assert "g2 (script): waiting" in runner.invoke(main, ["gate", "show", "cold-glass"]).output
