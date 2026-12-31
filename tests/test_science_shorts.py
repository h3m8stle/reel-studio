import json
import re
import sys
import wave
from hashlib import sha256
from pathlib import Path
from subprocess import run

import pytest
from click.testing import CliRunner
from test_video_review import VideoReviewer

from reel import gates
from reel.agents import AGENT_ADAPTERS
from reel.cli import main
from reel.pipeline import load_pipeline
from reel.video import VideoSettings, VideoState, show_gate


@pytest.fixture
def short_extension(channel, tmp_path, monkeypatch):
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=True)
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
    reads_images = True

    def __init__(self):
        self.judge = VideoReviewer()
        self.calls = []
        self.script = SCRIPT
        self.script_review_defects = []
        self.script_prompts = []
        self.review_contexts = []
        self.audience_brief: str | None = None
        self.art_directory = False
        self.duplicate_hook = False
        self.draft_depictions = {}
        self.art = {
            name: [["#ffcc55", f"M 100 100 L 900 100 L 500 {height} Z"]]
            for name, height in (("hook", 700), ("mechanism", 800), ("payoff", 900))
        }

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        if images:
            return self.judge.run(model, prompt, work, log, lock_fd, images=images)
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        stage = context["stage"]
        self.calls.append((stage, model))
        if self.audience_brief is not None and stage in {"script", "review-script"}:
            assert Path(context["inputs"]["brief"]).read_text() == self.audience_brief
        match stage:
            case "sources":
                (work / "research.md").write_text("Research: https://example.org/condensation\n")
            case "script":
                self.script_prompts.append(prompt)
                assert "example.org" in Path(context["inputs"]["research"]).read_text()
                (work / "script.md").write_text(self.script)
            case "review-script":
                self.review_contexts.append(context)
                assert Path(context["inputs"]["script"]).read_text() == self.script
                assert Path(context["inputs"]["research"]).read_text().startswith("Research:")
                (work / "review.json").write_text(json.dumps({"defects": self.script_review_defects}))
            case "illustrate":
                if plan := context["inputs"].get("scene-list"):
                    scenes = json.loads(Path(plan).read_bytes())
                    intent = {
                        scene["id"]: {
                            "depiction": self.draft_depictions.get(
                                scene["id"], f"Draft image for {scene['id']}"
                            ),
                            "focus": "",
                            "takeaway": f"Explain {scene['id']}",
                        }
                        for scene in scenes
                    }
                    (work / "intent.json").write_text(json.dumps(intent))
                if self.art_directory:
                    (work / "art.json").mkdir()
                else:
                    raw = json.dumps(self.art)
                    if self.duplicate_hook:
                        raw = r'{"h\u006fok": [], ' + raw[1:]
                    (work / "art.json").write_text(raw)
            case _:
                raise AssertionError(f"Unexpected stage: {stage}")
        return 0


@pytest.fixture
def short_video(channel, tmp_path, monkeypatch):
    return make_short(channel, tmp_path, monkeypatch, legacy=False)


def make_short(
    channel,
    tmp_path,
    monkeypatch,
    *,
    legacy,
    brief_text="Why does a cold glass get wet on the outside?\n",
    video_format="short",
):
    runner = CliRunner()
    adapter = ShortAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)

    brief = tmp_path / "brief.md"
    brief.write_text(brief_text)
    added = runner.invoke(main, ["pack", "add", "science-shorts"])
    assert added.exit_code == 0, added.output
    if legacy:
        # Recreate the completed G2-only pack with its historical manifest bytes.
        manifest = channel / "packs/science-shorts/pack.yaml"
        text = re.sub(r"(?m)^      - &short-\S+\n        id: ", "      - id: ", manifest.read_text())
        prefix, _, rest = text.partition("      - id: voice\n")
        checks = rest.split("\nchecks:\n")[1].split("  art-")[0]
        manifest.write_text(prefix.rstrip() + "\n\nchecks:\n" + checks)
    for args in (
        ["check"],
        ["new", "cold-glass", "--pipeline", f"science-shorts.{video_format}", "--brief", str(brief)],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
    return runner, adapter


@pytest.mark.parametrize(
    ("excerpt", "code", "valid"),
    [
        pytest.param("get wet on the outside?", "positioning-mismatch", False, id="brief-only"),
        pytest.param("Research:", "factual-error", False, id="research-only"),
        pytest.param("collect water from the air", "typo", True, id="narration"),
        pytest.param("— Cold glass section", "typo", True, id="script-source"),
    ],
)
def test_g2_review_anchors_must_quote_the_script(channel, short_video, excerpt, code, valid):
    runner, adapter = short_video
    adapter.script_review_defects = [
        {
            "code": code,
            "location": "line 2",
            "excerpt": excerpt,
            "suggestion": "Correct the quoted text.",
            "target": "script",
        }
    ]
    video = channel / "videos/cold-glass"

    result = runner.invoke(main, ["tick", video.name])

    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script"]
    review = video / "artifacts/review-script/review.json"
    if valid:
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'g2'" in result.output
        assert json.loads(review.read_bytes())["defects"][0]["excerpt"] == excerpt
    else:
        assert result.exit_code == 1, result.output
        assert "Stage 'review-script' failed" in result.output
        assert "does not occur in the reviewed artifacts" in result.output
        assert not review.exists()
        assert (video / "artifacts/script/script.md").read_text() == SCRIPT


def restore_script_review(channel, short_video, *, queued=True, valid=False, mixed=False):
    runner, adapter = short_video
    video = channel / "videos/cold-glass"
    first = runner.invoke(main, ["tick", video.name])
    assert first.exit_code == 0, first.output

    # Restore an older kit's promoted blocker, before or after it queued the writer.
    review = video / "artifacts/review-script/review.json"
    defect = {
        "code": "factual-error",
        "severity": "blocker",
        "location": "line 2",
        "excerpt": "collect water from the air" if valid or mixed else "Research:",
        "suggestion": "Correct the quoted text.",
        "target": "script",
        "status": "open",
    }
    defects = [defect]
    if mixed:
        defects.append({**defect, "code": "typo", "severity": "minor", "excerpt": "Research:"})
    review.write_text(json.dumps({"defects": defects}))
    state = VideoState.load(video)
    state.stages["review-script"].artifacts["review"] = sha256(review.read_bytes()).hexdigest()
    if queued:
        record = state.gates["g2"].cross_review
        record.rounds = 1
        record.round_pending = True
        identity = [defect["code"], defect["excerpt"], "script"]
        record.triggered_by = sha256(json.dumps([identity]).encode()).hexdigest()
        state.stages["script"].status = "pending"
    state.save(video)
    adapter.calls.clear()
    adapter.script_prompts.clear()
    adapter.review_contexts.clear()
    return video, defect


@pytest.mark.parametrize("scenario", ["promoted", "queued", "mixed", "exhausted", "running", "stopped"])
def test_g2_resumes_legacy_research_only_review_without_repair(channel, short_video, scenario):
    runner, adapter = short_video
    video, _ = restore_script_review(
        channel, short_video, queued=scenario != "promoted", mixed=scenario == "mixed"
    )
    state = VideoState.load(video)
    if scenario in {"exhausted", "running", "stopped"}:
        script = state.stages["script"]
        script.status = "running" if scenario == "running" else "failed"
        script.failures = 0 if scenario == "running" else 10
        if scenario == "stopped":
            state.gates["g2"].cross_review.escalation = "repair_failed"
            script.error = "Writer failed."
            # Even the frozen report must anchor every open defect in the retained draft.
            (channel / "packs/science-shorts/severities.yaml").write_text("severities:\n  typo: minor\n")
        script.attempt_fingerprint = script.fingerprint
        state.save(video)

    resumed = runner.invoke(main, ["tick", video.name])

    assert resumed.exit_code == 0, resumed.output
    assert [stage for stage, _ in adapter.calls] == ["review-script"]
    assert "previous_defects" not in adapter.review_contexts[0]
    review = video / "artifacts/review-script/review.json"
    assert json.loads(review.read_bytes())["defects"] == []
    assert "Waiting for gate 'g2'" in resumed.output
    shown = runner.invoke(main, ["gate", "show", video.name, "g2"])
    assert shown.exit_code == 0, shown.output
    assert "Cross-review: clear" in shown.output
    assert "repair_failed" not in shown.output


@pytest.mark.parametrize("change", ["prompt", "missing", "replacement"])
def test_g2_independent_writer_run_does_not_inherit_invalid_feedback(channel, short_video, change):
    runner, adapter = short_video
    video, _ = restore_script_review(channel, short_video)
    script = video / "artifacts/script/script.md"
    if change == "prompt":
        prompt = channel / "packs/science-shorts/script.md"
        prompt.write_text(prompt.read_text() + "\nRevise the opening.\n")
    elif change == "missing":
        script.unlink()
    else:
        script.write_text(SCRIPT + "\nResearch:\n")

    resumed = runner.invoke(main, ["tick", video.name])

    assert [stage for stage, _ in adapter.calls] == ["script", "review-script"], resumed.output
    assert "Reviewer's blocking defects" not in adapter.script_prompts[0]
    assert "previous_defects" not in adapter.review_contexts[0]
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'g2'" in resumed.output


@pytest.mark.parametrize("attempt", ["pending", "failed", "changed-prompt"])
def test_g2_keeps_valid_queued_feedback(channel, short_video, attempt):
    runner, adapter = short_video
    video, defect = restore_script_review(channel, short_video, valid=True)
    state = VideoState.load(video)
    if attempt == "failed":
        script = state.stages["script"]
        script.status = "failed"
        script.failures = 1
        script.attempt_fingerprint = script.fingerprint
        state.save(video)
    elif attempt == "changed-prompt":
        prompt = channel / "packs/science-shorts/script.md"
        prompt.write_text(prompt.read_text() + "\nRevise the opening.\n")
    adapter.script = SCRIPT.replace("collect water", "gather water")
    adapter.script_review_defects = [{**defect, "status": "resolved"}]

    resumed = runner.invoke(main, ["tick", video.name])

    assert resumed.exit_code == 0, resumed.output
    assert [stage for stage, _ in adapter.calls] == ["script", "review-script"]
    assert "Reviewer's blocking defects" in adapter.script_prompts[0]
    assert defect["excerpt"] in adapter.script_prompts[0]
    assert "previous_defects" in adapter.review_contexts[0]
    record = VideoState.load(video).gates["g2"].cross_review
    assert (record.rounds, record.runs) == (1, 4)


def test_g2_interrupted_discard_does_not_replay_the_invalid_review(channel, short_video, monkeypatch):
    runner, adapter = short_video
    video, _ = restore_script_review(channel, short_video, mixed=True)
    save = VideoState.save

    def interrupt(state, path):
        save(state, path)
        if not state.gates["g2"].cross_review.round_pending:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt)
        interrupted = runner.invoke(main, ["tick", video.name])
    assert interrupted.exit_code == 1, interrupted.output
    state = VideoState.load(video)
    record = state.gates["g2"].cross_review
    assert (record.triggered_by, record.round_pending, record.runs, record.rounds) == (None, False, 2, 1)
    assert state.stages["review-script"].status == "pending"

    resumed = runner.invoke(main, ["tick", video.name])
    assert resumed.exit_code == 0, resumed.output
    assert [stage for stage, _ in adapter.calls] == ["review-script"]
    assert "previous_defects" not in adapter.review_contexts[0]


def test_g2_valid_exhausted_repair_keeps_its_retry_limit(channel, short_video):
    runner, adapter = short_video
    video, _ = restore_script_review(channel, short_video, valid=True)
    state = VideoState.load(video)
    script = state.stages["script"]
    script.status = "failed"
    script.failures = 10
    script.error = "Writer failed."
    script.attempt_fingerprint = script.fingerprint
    state.save(video)

    resumed = runner.invoke(main, ["tick", video.name])

    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'g2'" in resumed.output
    assert adapter.calls == []
    state = VideoState.load(video)
    assert state.gates["g2"].cross_review.round_pending
    assert state.stages["script"].failures == 10
    shown = runner.invoke(main, ["gate", "show", video.name, "g2"])
    assert shown.exit_code == 0, shown.output
    assert "(repair_failed)" in shown.output
    assert "Last repair error: Writer failed." in shown.output
    assert "Blocking defect: [blocker] factual-error" in shown.output
    assert SCRIPT.strip() in shown.output


@pytest.mark.parametrize("stopped", [False, True])
def test_g2_invalid_queued_repair_at_cap_does_not_reuse_its_verdict(channel, short_video, stopped):
    runner, adapter = short_video
    video, _ = restore_script_review(channel, short_video)
    state = VideoState.load(video)
    state.gates["g2"].cross_review.runs = 12
    if stopped:
        state.gates["g2"].cross_review.escalation = "repair_failed"
        script = state.stages["script"]
        script.status = "failed"
        script.failures = 10
        script.attempt_fingerprint = script.fingerprint
        script.error = "Writer failed."
    state.save(video)

    resumed = runner.invoke(main, ["tick", video.name])

    assert resumed.exit_code == 0, resumed.output
    assert adapter.calls == []
    state = VideoState.load(video)
    record = state.gates["g2"].cross_review
    assert (record.runs, record.rounds, record.escalation) == (12, 1, "run_cap")
    assert not record.round_pending
    assert record.triggered_by is None
    assert state.stages["review-script"].status == "pending"


def test_g2_shows_material_audience_mismatch(channel, tmp_path, monkeypatch):
    brief = "Explain the wet glass to beginners. Do not assume prior knowledge of condensation.\n"
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False, brief_text=brief)
    adapter.audience_brief = brief
    adapter.script = SCRIPT.replace("from the air.", "from the air via condensation.")
    adapter.script_review_defects = [
        {
            "code": "positioning-mismatch",
            "target": "script",
            "location": "opening narration",
            "excerpt": "via condensation",
            "suggestion": "Condensation is new to this audience; explain it at first use.",
        }
    ]

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert adapter.review_contexts[0]["reviewed_artifacts"] == ["script"]
    gate = runner.invoke(main, ["gate", "show", "cold-glass", "g2"])
    assert gate.exit_code == 0, gate.output
    assert "positioning-mismatch at opening narration: 'via condensation'" in gate.output
    assert "explain it at first use" in gate.output
    revision = next(
        line.removeprefix("Revision: ") for line in gate.output.splitlines() if line.startswith("Revision: ")
    )
    approval = runner.invoke(main, ["approve", "cold-glass", "g2", revision])
    assert approval.exit_code == 1, approval.output
    assert "--accept-defects" in approval.output


NARRATION = "Vì sao ly lạnh bị ướt? Hơi nước trong không khí gặp lạnh. Nước ngưng tụ thành giọt."
WIDE = NARRATION.replace("Vì sao ly lạnh bị ướt?", "WWWWWWWWWWWWWWWWWWWWWWW?")


@pytest.fixture
def recorded_short(channel, short_video, tmp_path, monkeypatch):
    runner, adapter = short_video
    return seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{NARRATION} [C1]")


def seed_recording(channel, runner, adapter, tmp_path, monkeypatch, narration):
    adapter.script = SCRIPT.replace("A cold glass can collect water from the air. [C1]", narration)
    video = channel / "videos/cold-glass"
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    # Seed an already approved test channel, including the frozen output and reset review cycle.
    gate = show_gate(channel, video.name, "g2")
    assert gate.status == "waiting"
    assert gate.revision
    state = VideoState.load(video)
    record = state.gates["g2"]
    record.approved_revision = gate.revision
    pipeline = load_pipeline(channel, VideoSettings.read(video / "video.yaml").pipeline)
    script = next(stage for stage in pipeline.stages if stage.id == gate.stage)
    record.approved_output = gates.approval_output_digest(
        script, state.stages[script.id].fingerprint, gate.artifact_hashes
    )
    record.cross_review.reset_cycle()
    state.save(video)
    monkeypatch.setenv("REEL_RECORDINGS", str(tmp_path))
    return runner, adapter, video, json.loads(state.contents())


def add_take(video, tmp_path, sample=1, *, seconds=6, video_format="short"):
    wav = tmp_path / "take.wav"
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes([sample, 0]) * 16000 * seconds)
    digest = sha256(wav.read_bytes()).hexdigest()
    take = wav.rename(tmp_path / f"{digest}.wav")
    (video / "video.yaml").write_text(
        f"pipeline: science-shorts.{video_format}\n"
        f'params:\n  recording_sha256: "{digest}"\n  art_direction: ""\n'
    )
    return take


def test_short_requires_the_declared_take_only_after_g2(recorded_short, tmp_path):
    runner, adapter, video, _ = recorded_short
    missing = runner.invoke(main, ["tick", video.name])
    assert missing.exit_code == 1, missing.output
    assert "recording_sha256" in missing.output
    take = add_take(video, tmp_path)
    take.write_bytes(b"different recording")
    failed = runner.invoke(main, ["tick", video.name])
    assert failed.exit_code == 1, failed.output
    assert "SHA-256" in failed.output
    assert not (video / "artifacts/voice/voice.wav").exists()
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script"]


def stub_whisper(tmp_path, monkeypatch, text, *, start_ms=0):
    words = [[word, start_ms + i * 300, start_ms + i * 300 + 280] for i, word in enumerate(text.split())]
    stub_word_times(tmp_path, monkeypatch, words)


def stub_word_times(tmp_path, monkeypatch, words):
    python = tmp_path / "runtime/bin/python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(words)}\nEOF\n")
    python.chmod(0o755)
    monkeypatch.setenv("REEL_WHISPER_HOME", str(tmp_path))


@pytest.mark.parametrize("start_ms", [-300, 621])
def test_invalid_whisper_timing_cannot_reach_style(recorded_short, tmp_path, monkeypatch, start_ms):
    runner, _, video, _ = recorded_short
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION, start_ms=start_ms)
    failed = runner.invoke(main, ["tick", video.name])
    assert failed.exit_code == 1, failed.output
    assert "word times" in failed.output
    assert not (video / "artifacts/plan").exists()


@pytest.mark.parametrize(
    ("narration", "affected"),
    [
        # Neither of the two full cards is one of the three sampled scenes.
        (
            "Bắt đầu đo. Ta ghi màu và đo độ ẩm ở nơi có lớp không "
            "khí này rồi so sánh với số đo ban đầu. Ghi giờ. Đọc số. Đổi chỗ. Đo lại. So sánh.",
            "scene-002 through scene-003",
        ),
        # Each adjacent pair fits on its own, but keeping both units would join three cards.
        (
            "Ta sẽ đo xem lớp không khí đó có chạm vào mặt ngoài vỏ hộp hay chưa.",
            "scene-001 through scene-003",
        ),
        # Within the total budget, but neither side of the protected unit is a legal cut.
        ("Ta đang đo xem lớp không khí ở đó có ôm mặt ngoài ly?", "scene-001 through scene-003"),
    ],
)
def test_short_blocks_oversized_protected_cards_before_style(
    channel, short_video, tmp_path, monkeypatch, narration, affected
):
    runner, adapter, video, _ = seed_recording(
        channel, *short_video, tmp_path, monkeypatch, f"{narration} [C1]"
    )
    add_take(video, tmp_path, seconds=14)
    stub_whisper(tmp_path, monkeypatch, narration)
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert f"{affected}: caption cannot fit" in result.output
    assert not (video / "artifacts/plan").exists()
    assert not (video / "artifacts/style").exists()
    assert not any(stage == "illustrate" for stage, _ in adapter.calls)


@pytest.mark.parametrize("air", ["khí", "khi\u0301"], ids=["nfc", "decomposed-i"])
def test_short_keeps_a_chain_that_fits_without_rewriting_source(
    channel, short_video, tmp_path, monkeypatch, air
):
    narration = f"Ta sẽ đo xem lớp không {air} ở đó có ôm mặt ngoài ly?"
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, narration)
    result = runner.invoke(main, ["tick", video.name])
    assert "Waiting for gate 'style'" in result.output
    plan = video / "artifacts/plan"
    assert (plan / "captions.srt").read_bytes() == (
        "1\n00:00:00,000 --> 00:00:01,780\nTa sẽ đo xem lớp không\n\n"
        f"2\n00:00:01,800 --> 00:00:03,580\n{air} ở đó có ôm mặt\n\n"
        "3\n00:00:03,600 --> 00:00:04,180\nngoài ly?\n"
    ).encode()
    cards = json.loads((plan / "scenes.json").read_bytes())
    assert [scene["data"]["caption"] for scene in cards] == [
        f"Ta sẽ đo xem lớp không {air}\nở đó có ôm mặt ngoài ly?"
    ] * 3
    style = video / "artifacts/style"
    storyboard = (style / "storyboard.md").read_text()
    assert re.findall(r"Caption frames: (.*)", storyboard) == ["0–54", "54–108", "108–126"]
    hook = (style / "hook.svg").read_text()
    assert f"Ta sẽ đo xem lớp không {air}</text>" in hook
    if sys.platform != "darwin":
        assert 'font-size="49"' in hook


def test_short_preserves_caption_phrases(channel, short_video, tmp_path, monkeypatch):
    narration = (
        "Ánh sáng chiếu mặt ngoài vỏ hộp nhựa. "
        "Ta soi qua lớp vải và nhìn rõ màu ở sát mặt ngoài, "
        "rồi so sánh hai tấm vải dưới ánh đèn trong phòng. "
        "Đo nhiệt độ không khí quanh hộp nhé."
    )
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path, seconds=14)
    stub_whisper(tmp_path, monkeypatch, narration)
    result = runner.invoke(main, ["tick", video.name])
    assert "Waiting for gate 'style'" in result.output
    plan = video / "artifacts/plan"
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    assert caption_text(cues) == narration
    assert cues[2] == "3\n00:00:06,000 --> 00:00:06,280\nngoài,"
    cards = [scene["data"]["caption"] for scene in json.loads((plan / "scenes.json").read_bytes())]
    assert "mặt ngoài" in cards[0]
    assert "mặt ngoài," in cards[1]
    assert "ngoài," not in cards
    assert "không khí" in cards[-1]


def test_short_plan_needs_timing_anchors_and_preserves_approved_words(recorded_short, tmp_path, monkeypatch):
    runner, _, video, _ = recorded_short
    take = add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, "Something completely unrelated")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert "align" in result.output
    assert not (video / "artifacts/plan").exists()
    assert (video / "artifacts/voice/voice.wav").read_bytes() == take.read_bytes()

    stub_whisper(tmp_path, monkeypatch, NARRATION.replace("ướt", "ước").replace("giọt", "giật"))
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    plan = video / "artifacts/plan"
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    assert cues[0].startswith("1\n00:00:00,000 --> 00:00:01,780")
    assert cues[1].splitlines()[1].endswith("--> 00:00:03,880")
    # The scene covers the silent tail, not the spoken caption.
    assert cues[-1].splitlines()[1].endswith("--> 00:00:05,380")
    text = " ".join(word for cue in cues for line in cue.splitlines()[2:] for word in line.split())
    assert text == NARRATION
    alignment = json.loads((plan / "alignment.json").read_bytes())
    assert alignment["heard_ms"][5][0] == "ước?"
    assert alignment["estimated_words"] == [6, 18]
    scenes = json.loads((plan / "scenes.json").read_bytes())
    assert scenes[0]["data"]["start_ms"] == 0
    assert scenes[-1]["data"]["end_ms"] == 6000
    assert len({item["id"] for item in scenes}) == len(cues)
    for first, second in zip(scenes, scenes[1:], strict=False):
        assert first["data"]["end_ms"] == second["data"]["start_ms"]


def test_estimated_first_word_starts_after_leading_silence(recorded_short, tmp_path, monkeypatch):
    runner, _, video, _ = recorded_short
    add_take(video, tmp_path, seconds=12)
    stub_whisper(tmp_path, monkeypatch, NARRATION.replace("Vì", "Vị"), start_ms=6000)
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    plan = video / "artifacts/plan"
    assert (plan / "captions.srt").read_text().startswith("1\n00:00:06,000 --> ")
    assert json.loads((plan / "scenes.json").read_bytes())[0]["data"]["start_ms"] == 0
    assert json.loads((plan / "alignment.json").read_bytes())["estimated_words"] == [1]


def caption_text(cues):
    return " ".join(" ".join(cue.splitlines()[2:]) for cue in cues)


@pytest.mark.parametrize("previous_end", [1780, 2600, 2700, 2800], ids=["inside", "gap", "touch", "overlap"])
def test_missing_onset_keeps_scene_cut_in_speech_gap(recorded_short, tmp_path, monkeypatch, previous_end):
    runner, _, video, _ = recorded_short
    add_take(video, tmp_path)
    rows = [[word, i * 300, i * 300 + 280] for i, word in enumerate(NARRATION.split()[:6])]
    rows[-1][2] = previous_end
    # Omit Hơi. Interpolating between ướt? (1500) and nước (2700) proposes a cut at 2100.
    rows.extend([word, 2700 + i * 300, 2980 + i * 300] for i, word in enumerate(NARRATION.split()[7:]))
    stub_word_times(tmp_path, monkeypatch, rows)
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    plan = video / "artifacts/plan"
    scenes = [scene["data"] for scene in json.loads((plan / "scenes.json").read_bytes())]
    cut = scenes[0]["end_ms"]
    assert scenes[0]["start_ms"] == 0
    assert cut == scenes[1]["start_ms"]
    assert scenes[1]["end_ms"] == scenes[2]["start_ms"]
    assert scenes[-1]["end_ms"] == 6000
    if previous_end <= 2700:
        assert previous_end <= cut <= 2700
    if previous_end == 1780 or previous_end > 2700:
        assert cut == 2100
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    end = min(cut, previous_end)
    assert cues[0].splitlines()[1] == f"00:00:00,000 --> 00:00:0{end // 1000},{end % 1000:03}"
    assert cues[1].splitlines()[1].startswith("00:00:02,700 --> ")
    assert caption_text(cues) == NARRATION
    assert json.loads((plan / "alignment.json").read_bytes())["estimated_words"] == [7]


@pytest.mark.parametrize("replacement", [[], [["sai", 7600, 8050]]])
def test_cues_use_only_speech_inside_each_caption(recorded_short, tmp_path, monkeypatch, replacement):
    runner, _, video, _ = recorded_short
    add_take(video, tmp_path, seconds=12)
    rows = [[word, 6000 + i * 300, 6280 + i * 300] for i, word in enumerate(NARRATION.split())]
    # Delete both outer words. Across the first caption break omit two words or
    # substitute a single ASR span that cannot safely be divided between cues.
    stub_word_times(tmp_path, monkeypatch, rows[1:5] + replacement + rows[7:-1])
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    plan = video / "artifacts/plan"
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    assert [cue.splitlines()[1] for cue in cues] == [
        "00:00:06,300 --> 00:00:07,480",
        "00:00:08,100 --> 00:00:09,880",
        "00:00:09,900 --> 00:00:11,080",
    ]
    assert " ".join(word for cue in cues for word in " ".join(cue.splitlines()[2:]).split()) == NARRATION
    assert json.loads((plan / "alignment.json").read_bytes())["estimated_words"] == [1, 6, 7, 18]
    scenes = [scene["data"] for scene in json.loads((plan / "scenes.json").read_bytes())]
    assert scenes[0]["start_ms"] == 0
    assert scenes[-1]["end_ms"] == 12000
    assert [scene["end_ms"] for scene in scenes[:-1]] == [scene["start_ms"] for scene in scenes[1:]]


@pytest.mark.parametrize(("width", "spread"), [(0, False), (0, True), (500, False)])
def test_caption_requires_positive_speech_scene_intersection(
    recorded_short, tmp_path, monkeypatch, width, spread
):
    runner, _, video, _ = recorded_short
    add_take(video, tmp_path)
    rows = [[word, i * 300, i * 300 + 280] for i, word in enumerate(NARRATION.split())]
    for i, row in enumerate(rows[:6]):
        row[1] = i * 300 if spread else 1500
        row[2] = row[1] + (width if i < 5 else 0)
    stub_word_times(tmp_path, monkeypatch, rows)
    result = runner.invoke(main, ["tick", video.name])
    plan = video / "artifacts/plan"
    if width:
        assert result.exit_code == 0, result.output
        assert (plan / "captions.srt").read_text().startswith("1\n00:00:01,500 --> 00:00:01,800")
    else:
        assert result.exit_code == 1, result.output
        assert "Cannot align caption 1" in result.output
        assert not plan.exists()


def test_split_decimal_preserves_whisper_rows_and_approved_caption(
    channel, short_video, tmp_path, monkeypatch
):
    # Three preview beats make the value/unit timing boundary observable.
    script = "Đo 0.5 mL. [C1]"
    runner, _, video, before = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    rows = [
        ["Đo", 0, 200],
        ["0", 910, 1050],
        [".5", 1060, 1470],
        ["mL.", 1530, 1920],
    ]
    stub_word_times(tmp_path, monkeypatch, rows)
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    plan = video / "artifacts/plan"
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    assert cues[1] == "2\n00:00:00,910 --> 00:00:01,470\n0.5"
    assert cues[2] == "3\n00:00:01,530 --> 00:00:01,920\nmL."
    alignment = json.loads((plan / "alignment.json").read_bytes())
    assert alignment["heard_ms"] == rows
    assert alignment["estimated_words"] == []
    assert json.loads((video / "state.json").read_bytes())["gates"]["g2"] == before["gates"]["g2"]


@pytest.mark.parametrize(
    ("written", "spoken", "end"),
    [
        ("1 mL, 2 mL.", "một mi li lít, hai mi li lít.", "03,280"),
        ("0.5 mL.", "không phẩy năm mi li lít.", "02,680"),
        ("0.5 mL.", "0.5 mL.", "01,480"),
        ("(0.5 mL).", "không phẩy năm mi li lít.", "02,680"),
        ("“2 mL”.", "2 mL.", "01,480"),
        ("2 mL.", "(hai mi li lít).", "02,080"),
        ("2 mL.", "(2 mL).", "01,480"),
        ("2 mL.", "“hai mi li lít.”", "02,080"),
        ("12 mL.", "12 mL.", "01,480"),
        ("2 mL, 2 mL.", "hai mi li lít, hai mi li lít.", "03,280"),
    ],
)
def test_quantity_uses_complete_speech_span(
    channel, short_video, tmp_path, monkeypatch, written, spoken, end
):
    narration = f"Đo lượng nước. {written} [C1] Kết quả đây."
    runner, _, video, before = seed_recording(channel, *short_video, tmp_path, monkeypatch, narration)
    add_take(video, tmp_path)
    heard = f"Đo lượng nước. {spoken} Kết quả đây."
    stub_whisper(tmp_path, monkeypatch, heard)
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    plan = video / "artifacts/plan"
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    assert cues[1] == f"2\n00:00:00,900 --> 00:00:{end}\n{written}"
    alignment = json.loads((plan / "alignment.json").read_bytes())
    assert [row[0] for row in alignment["heard_ms"]] == heard.split()
    assert alignment["estimated_words"] == []
    assert json.loads((video / "state.json").read_bytes())["gates"]["g2"] == before["gates"]["g2"]
    assert not (video / "artifacts/scene").exists()


@pytest.mark.parametrize(
    ("written", "spoken", "diagnostic"),
    [
        ("1 mL, 2 mL", "một mi li lít, ba mi li lít", "Conflicting"),
        ("1 mL, 2 mL", "hai mi li lít, một mi li lít", "Conflicting"),
        ("2 mL", "3 mL", "Conflicting"),
        ("2 mL", "hai lít", "Conflicting"),
        ("0.5 mL", "05 mL", "Conflicting"),
        ("0.5 mL", "0 .6 mL", "Conflicting"),
        ("0.5 mL", "0 .5 ML", "Ambiguous"),
        ("0.5 mL", "“0” .5 mL", "Ambiguous"),
        ("0.5 mL", "0 .5 “mL”", "Ambiguous"),
        ("2 mL", "mười hai mi li lít", "Conflicting"),
        ("2 mL", "hai mi li lít hai mi li lít", "Ambiguous"),
        ("2 mL", "-2 mL", "Conflicting"),
        ("2 mL", "2 L", "Conflicting"),
        ("2 mL", "hai mi li lít thôi", "Ambiguous"),
        ("2 mL", "khoảng hai mi li lít", "Ambiguous"),
        ("1 mL, 2 mL", "một mi li lít", "Missing"),
        ("2 mL", "hai mi li lít ở đây. Có hai mi li lít", "Ambiguous"),
        ("12 mL", "mười hai mi li lít", "Unsupported"),
        ("1.25 mL", "một phẩy hai năm mi li lít", "Unsupported"),
        ("2 kg", "hai ki lô gam", "Unsupported"),
        ("2 ML", "hai mi li lít", "Unsupported"),
        ("2 mL", "2 ML", "Conflicting"),
        ("(2 mL)", "ba mi li lít", "Conflicting"),
        ("(0.5 mL)", "05 mL", "Conflicting"),
        ("(-2 mL)", "hai mi li lít", "Unsupported"),
        ("(2 ML)", "hai mi li lít", "Unsupported"),
        ("(2 mL]", "hai mi li lít", "Unsupported"),
        ("(2 mL", "hai mi li lít", "Unsupported"),
        ("2 mL)", "hai mi li lít", "Unsupported"),
        ("(2) mL", "hai mi li lít", "Unsupported"),
        ("(2 kg)", "2 kg", "Unsupported"),
        ("hai mi li lít", "ba mi li lít", "Conflicting"),
    ],
)
def test_unproven_quantity_cannot_be_estimated(
    channel, short_video, tmp_path, monkeypatch, written, spoken, diagnostic
):
    narration = f"Đo lượng nước. Có {written} ở đây. [C1] Thử lại nhé."
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, narration)
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, narration.replace(written, spoken).replace(" [C1]", ""))
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert f"{diagnostic} quantity" in result.output
    assert not (video / "artifacts/plan").exists()
    assert not (video / "artifacts/style").exists()


@pytest.mark.parametrize(
    ("written", "heard"),
    [
        ("Có cần thêm không? 2 mL là đủ.", "Có cần thêm không? hai mi li lít là đủ."),
        ("Rót 250mL nước lạnh.", "Rót 250mL nước mát."),
        ("Rót phần nước còn lại (2 mL) vào ly.", "Rót phần nước còn lại hai mi li lít vào ly."),
        ("Rót « 2 mL » vào ly.", "Rót hai mi li lít vào ly."),
        ("Rót 2 mL vào ly.", "Rót « hai mi li lít » vào ly."),
        ("Đọc “rót 2 mL”.", "Đọc “rót 2 mL.”"),
        ("Đọc “rót 2 mL”.", "Đọc “rót hai mi li lít.”"),
        ('Đọc "rót 2 mL".', 'Đọc "rót hai mi li lít."'),
        ("Đọc “ rót 2 mL ”.", "Đọc “ rót hai mi li lít ”."),
        (
            "Đọc “lấy ly sạch và rót thật chậm vào ly 0.5 mL”.",
            "Đọc “lấy ly sạch và rót thật chậm vào ly không phẩy năm mi li lít.”",
        ),
        ("Đọc “O'Brien rót 2 mL”.", "Đọc “O'Brien rót hai mi li lít.”"),
        ("Không (2 mL) đâu.", "Không (hai mi li lít) đâu."),
        ("Đọc “rót 12 mL”.", "Đọc “rót 12 mL.”"),
        ("Đọc “rót (2 mL)”.", "Đọc “rót (hai mi li lít).”"),
    ],
)
def test_quantity_does_not_absorb_prose(channel, short_video, tmp_path, monkeypatch, written, heard):
    script = f"Đo trước. {written} [C1] Thử lại."
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path, seconds=12)
    stub_whisper(tmp_path, monkeypatch, f"Đo trước. {heard} Thử lại.")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    plan = video / "artifacts/plan"
    cues = (plan / "captions.srt").read_text().strip().split("\n\n")
    assert caption_text(cues) == script.replace(" [C1]", "")
    alignment = json.loads((plan / "alignment.json").read_bytes())
    assert [row[0] for row in alignment["heard_ms"]] == f"Đo trước. {heard} Thử lại.".split()


@pytest.mark.parametrize(
    "extra", ["hai mi li lít", "2 mL", "không phẩy năm mi li lít", "0.5 mL", "“2 mL.”", "0 .5 mL"]
)
def test_unrequested_millilitres_block_style(channel, short_video, tmp_path, monkeypatch, extra):
    script = "Đo trước. Rót nước vào ly. [C1] Thử lại."
    runner, adapter, video, before = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, f"Đo trước. Rót {extra} nước vào ly. Thử lại.")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert "Extra quantity" in result.output
    assert not (video / "artifacts/plan").exists()
    assert not (video / "artifacts/style").exists()
    assert "illustrate" not in [stage for stage, _ in adapter.calls]
    assert json.loads((video / "state.json").read_bytes())["gates"]["g2"] == before["gates"]["g2"]


@pytest.mark.parametrize("heard", ["2 lần", "mười hai mi li lít", "1 hai lít"])
def test_no_new_quantity_rule_for_other_readings(channel, short_video, tmp_path, monkeypatch, heard):
    script = "Đo trước. Rót nước vào ly. [C1] Thử lại."
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, f"Đo trước. Rót {heard} nước vào ly. Thử lại.")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output


@pytest.mark.parametrize(
    ("written", "heard"),
    [
        ("Đọc “rót 2 mL”.", "Đọc “rót 2 ML.”"),
        ("Đọc “rót 2 mL”.", "Đọc “rót ba mi li lít.”"),
        ("Đọc “rót 2 mL”.", "Đọc “rót mười hai mi li lít.”"),
        ("Đọc “rót 2 mL”.", "Đọc “rót hai mi li lít]."),
        ("Rót 2 mL.", "Rót “2” mL."),
        ("Rót 2 mL.", "Rót 2 “mL”."),
        ("Rót “2” mL.", "Rót 2 mL."),
        ("Rót 2 “mL”.", "Rót 2 mL."),
        ("Rót “2” mL.", "Rót “2” mL."),
        ("Rót 2 “mL”.", "Rót 2 “mL”."),
        ("Rót “ 2 ” mL.", "Rót 2 mL."),
        ("Rót 2 mL.", "Rót 2 “ mL ”."),
        ("Rót 2 mL.", "Rót “hai” mi li lít."),
        ("Rót “hai” mi li lít.", "Rót “hai” mi li lít."),
        ("Rót hai mi “li lít”.", "Rót hai mi “li lít”."),
        ("Rót “ hai ” mi li lít.", "Rót “ hai ” mi li lít."),
        ("Rót 2 mL.", "Rót hai “mi li lít”."),
        ("Đọc “rót 2” “mL”.", "Đọc “rót 2 mL”."),
        ("Đọc “rót 2 mL”.", "Đọc “rót hai” “mi li lít”."),
    ],
)
def test_quoted_quantity_must_be_complete_and_equal(
    channel, short_video, tmp_path, monkeypatch, written, heard
):
    script = f"Đo trước. {written} [C1] Thử lại."
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, f"Đo trước. {heard} Thử lại.")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert "quantity" in result.output
    assert not (video / "artifacts/plan").exists()


@pytest.mark.parametrize(
    ("written", "heard"),
    [
        ("Đọc “rót nước”.", "Đọc “rót nước hai mi li lít.”"),
        ("Đọc “rót nước”.", "Đọc “rót nước 0.5 mL”."),
        ("Đọc “rót nước”.", "Đọc “rót nước (2 mL)”."),
        ("Đọc “rót nước”.", "Đọc “rót nước (hai mi li lít).”"),
        ("Không rót nước.", "Không (hai mi li lít) rót nước."),
    ],
)
def test_extra_quoted_quantity_blocks_plan(channel, short_video, tmp_path, monkeypatch, written, heard):
    script = f"Đo trước. {written} [C1] Thử lại."
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, f"Đo trước. {heard} Thử lại.")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert "Extra quantity" in result.output
    assert not (video / "artifacts/plan").exists()


def test_quantity_cannot_move_to_a_repeated_instruction(channel, short_video, tmp_path, monkeypatch):
    script = "Đo trước. Rót 2 mL nhé. [C1] Rót nhé."
    runner, _, video, _ = seed_recording(channel, *short_video, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, "Đo trước. Rót nhé. Rót hai mi li lít nhé.")
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 1, result.output
    assert "Ambiguous quantity" in result.output
    assert not (video / "artifacts/plan").exists()


@pytest.mark.parametrize("extra", ["", "thêm ", " nữa"])
def test_quantity_at_transcript_edge_needs_a_true_boundary(
    channel, short_video, tmp_path, monkeypatch, extra
):
    runner, adapter = short_video
    # Use a single sourced claim with quantities at both transcript edges.
    script = "1 mL và lượng nước đo được là 2 mL. [C1]"
    runner, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, script)
    add_take(video, tmp_path)
    heard = "một mi li lít và lượng nước đo được là hai mi li lít"
    stub_whisper(tmp_path, monkeypatch, extra + heard if extra.endswith(" ") else heard + extra)
    result = runner.invoke(main, ["tick", video.name])
    if extra:
        assert result.exit_code == 1, result.output
        assert "Ambiguous quantity" in result.output
        assert not (video / "artifacts/plan").exists()
    else:
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'style'" in result.output


def test_transcription_uses_verified_audio_even_during_a_voice_edit(recorded_short, tmp_path, monkeypatch):
    runner, _, video, _ = recorded_short
    take = add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    python = tmp_path / "runtime/bin/python"
    # Replace the official WAV while the recognizer reads, then restore it before style.
    python.write_text(
        "#!/bin/sh\n"
        'voice="$OFFICIAL_VOICE"\n'
        'mv "$voice" "$voice.saved" || exit 1\n'
        'printf "different audio" > "$voice"\n'
        'cmp -s - "$voice.saved"\n'
        "result=$?\n"
        'mv "$voice.saved" "$voice" || exit 1\n'
        'if [ "$result" != 0 ]; then echo "[]"; exit 0; fi\n' + python.read_text()
    )
    monkeypatch.setenv("OFFICIAL_VOICE", str(video / "artifacts/voice/voice.wav"))
    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    assert take.stem in (video / "artifacts/style/hook.svg").read_text()


def test_replaced_voice_cannot_change_the_preview_without_selecting_a_new_take(
    recorded_short, tmp_path, monkeypatch
):
    runner, _, video, _ = recorded_short
    take = add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    first = runner.invoke(main, ["tick", video.name])
    assert first.exit_code == 0, first.output
    artifacts = video / "artifacts"
    preview = artifacts / "style/hook.svg"
    original = preview.read_bytes()
    voice = artifacts / "voice/voice.wav"
    with voice.open("r+b") as replacement:
        replacement.seek(-2, 2)
        replacement.write(b"\x02\x00")
    refused = runner.invoke(main, ["tick", video.name])
    assert refused.exit_code == 1, refused.output
    assert "SHA-256 mismatch" in refused.output
    assert preview.read_bytes() == original

    voice.write_bytes(take.read_bytes())
    recovered = runner.invoke(main, ["tick", video.name])
    assert recovered.exit_code == 0, recovered.output
    assert "Waiting for gate 'style'" in recovered.output
    assert preview.read_bytes() == original


def test_style_binds_three_captioned_frames_to_the_exact_take(recorded_short, tmp_path, monkeypatch):
    runner, adapter, video, before = recorded_short
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    revisions = []
    for sample in (1, 2):
        take = add_take(video, tmp_path, sample)
        result = runner.invoke(main, ["tick", video.name])
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'style'" in result.output
        gate = runner.invoke(main, ["gate", "show", video.name, "style"])
        assert gate.exit_code == 0, gate.output
        revisions.append(next(line for line in gate.output.splitlines() if line.startswith("Revision: ")))
        for beat, text in (("hook", "Vì sao"), ("mechanism", "Hơi nước"), ("payoff", "Nước ngưng tụ")):
            path = f"artifacts/style/{beat}.svg"
            assert path in gate.output
            frame = (video / path).read_text()
            assert 'viewBox="0 0 1080 1920"' in frame
            assert text in frame
            assert take.stem in frame
        assert not (video / "artifacts/scene").exists()
        state = json.loads((video / "state.json").read_bytes())
        assert state["g1_revision"] == before["g1_revision"]
        assert state["gates"]["g2"] == before["gates"]["g2"]
        for name in ("sources", "script", "review-script"):
            assert state["stages"][name] == before["stages"][name]
    assert revisions[0] != revisions[1]
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script", "illustrate"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires AppKit text measurements")
def test_wide_caption_fits_the_approved_portrait_card(channel, short_video, tmp_path, monkeypatch):
    runner, adapter = short_video
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{WIDE} [C1]")
    stub_whisper(tmp_path, monkeypatch, WIDE)
    add_take(video, tmp_path)

    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    board = (video / "artifacts/style/hook.svg").read_text()
    caption = next(line for line in board.splitlines() if WIDE.split()[0] in line)
    assert 'font-size="40"' in caption
    width = re.search(r'textLength="([0-9.]+)"', caption)
    assert width
    # The renderer fits this row to the 896px available inside the 960px card.
    assert float(width[1]) == pytest.approx(893, abs=2)


@pytest.mark.parametrize("changed", ["art", "beats", "scene-list", "subtitles"])
def test_style_metadata_describes_the_bytes_rendered(channel, short_video, tmp_path, changed):
    _, adapter = short_video
    beats = {"hook": "Original caption", "mechanism": "Middle", "payoff": "End"}
    # With four scenes, mechanism samples the earlier middle scene; scene 3 is not sampled.
    captions = ("Original caption", "Middle", "Not sampled", "End")
    scenes = [
        {"id": f"scene-{i + 1:03}", "data": {"start_ms": i * 1000, "end_ms": (i + 1) * 1000, "caption": text}}
        for i, text in enumerate(captions)
    ]
    subtitles = "\n".join(
        f"{i + 1}\n00:00:0{i},000 --> 00:00:0{i + 1},000\n{text}\n" for i, text in enumerate(captions)
    )
    originals = {
        "art": json.dumps(adapter.art).encode(),
        "beats": json.dumps(beats).encode(),
        "scene-list": json.dumps(scenes).encode(),
        "subtitles": subtitles.encode(),
        "voice": b"take",
    }
    paths = {name: tmp_path / name for name in originals}
    for name, path in paths.items():
        path.write_bytes(originals[name])

    if changed == "art":
        adapter.art["hook"][0][0] = "#123abc"
        replacement = json.dumps(adapter.art).encode()
    elif changed == "subtitles":
        replacement = originals[changed].replace(b"\n", b"\r\n")
    else:
        replacement = b" \n" + originals[changed] + b"\n\n"
    (tmp_path / "alternate").write_bytes(replacement)
    # Use distinct files: the saved descriptor still sees B after the pathname returns to A.
    wrapper = tmp_path / "render.py"
    wrapper.write_text(
        """\
import json
import os
import runpy
import sys
from pathlib import Path

sys.path.insert(0, os.getcwd())
target = Path(json.loads(os.environ["REEL_INPUTS"])[sys.argv.pop()])
original = target.with_name("original")
alternate = target.with_name("alternate")
open_file = Path.open

def interleave(path, mode="r", *args, **kwargs):
    if path != target or mode != "rb" or not alternate.exists():
        return open_file(path, mode, *args, **kwargs)
    target.replace(original)
    try:
        alternate.replace(target)
        return open_file(target, mode, *args, **kwargs)
    finally:
        original.replace(target)

Path.open = interleave
runpy.run_path("style.py", run_name="__main__")
"""
    )
    run(
        [sys.executable, "-B", "--", str(wrapper), changed],
        cwd=channel / "packs/science-shorts",
        env={
            "REEL_INPUTS": json.dumps({name: str(path) for name, path in paths.items()}),
            "REEL_PARAMS": json.dumps({"recording_sha256": sha256(originals["voice"]).hexdigest()}),
            "REEL_STAGING": str(tmp_path),
        },
        shell=False,
        check=True,
    )
    assert {name: path.read_bytes() for name, path in paths.items()} == originals
    expected = {name: sha256(raw).hexdigest() for name, raw in (originals | {changed: replacement}).items()}
    for beat, caption in beats.items():
        frame = (tmp_path / f"{beat}.svg").read_text()
        assert f">{caption}</text>" in frame
        assert f'fill="{adapter.art[beat][0][0]}"' in frame
        assert json.loads(frame.partition("<metadata>")[2].partition("</metadata>")[0]) == expected


def test_art_read_error_retries_identical_drawing(channel, recorded_short, tmp_path, monkeypatch):
    runner, adapter, video, _ = recorded_short
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    pack = channel / "packs/science-shorts"
    manifest = pack / "pack.yaml"
    # Keep the check definition, input bytes and permissions fixed across both attempts.
    fault = tmp_path / "unavailable"
    fault.touch()
    (pack / "read_art.py").write_text(
        "import os, runpy\n"
        "from pathlib import Path\n"
        f"if Path({str(fault)!r}).exists():\n"
        "    os.environ['REEL_ARTIFACT'] += '.missing'\n"
        "runpy.run_path('style.py', run_name='__main__')\n"
    )
    prefix, check = manifest.read_text().split("  art-shapes:")
    check = check.replace("style.py, check]", "read_art.py, check]").replace(
        "uses: [style.py", "uses: [read_art.py, style.py"
    )
    manifest.write_text(prefix + "  art-shapes:" + check)
    failed = runner.invoke(main, ["tick", video.name])
    assert failed.exit_code == 1, failed.output
    assert "could not be completed" in failed.output
    assert not (video / "artifacts/illustrate").exists()
    assert not (video / "artifacts/style").exists()

    fault.unlink()
    retried = runner.invoke(main, ["tick", video.name])
    assert retried.exit_code == 0, retried.output
    assert "Waiting for gate 'style'" in retried.output
    assert (video / "artifacts/illustrate/art.json").read_bytes() == json.dumps(adapter.art).encode()


@pytest.mark.parametrize("invalid", ["malformed", "directory", "duplicate"])
def test_bad_art_blocks_preview_and_can_be_retried(recorded_short, tmp_path, monkeypatch, invalid):
    runner, adapter, video, _ = recorded_short
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    good = adapter.art["hook"]
    if invalid == "directory":
        adapter.art_directory = True
    elif invalid == "duplicate":
        adapter.duplicate_hook = True
    else:
        adapter.art["hook"] = [["url(https://example.com)", "M 1 2 Z"]]
    failed = runner.invoke(main, ["tick", video.name])
    assert failed.exit_code == 1, failed.output
    assert "art-shapes did not pass" in failed.output
    if invalid == "directory":
        assert "expected a JSON file, not a directory" in failed.output
    elif invalid == "duplicate":
        assert "Duplicate key 'hook'" in failed.output
    assert not (video / "artifacts/illustrate").exists()
    assert not (video / "artifacts/style").exists()
    cached = runner.invoke(main, ["tick", video.name])
    assert cached.exit_code == 1, cached.output
    assert "cached result" in cached.output
    assert not (video / "artifacts/illustrate").exists()
    assert not (video / "artifacts/style").exists()
    before = json.loads((video / "state.json").read_bytes())
    adapter.art_directory = False
    adapter.duplicate_hook = False
    adapter.art["hook"] = good
    retried = runner.invoke(main, ["tick", video.name])
    assert retried.exit_code == 0, retried.output
    assert "Waiting for gate 'style'" in retried.output
    after = json.loads((video / "state.json").read_bytes())
    assert after["g1_revision"] == before["g1_revision"]
    assert after["gates"]["g2"] == before["gates"]["g2"]
    for stage in ("sources", "script", "review-script", "voice", "plan"):
        assert after["stages"][stage] == before["stages"][stage]


@pytest.mark.parametrize("empty_roles", [("hook", "mechanism", "payoff"), ("mechanism",)])
def test_style_rejects_any_frame_without_fill(recorded_short, tmp_path, monkeypatch, empty_roles):
    runner, adapter, video, _ = recorded_short
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    line = ["#ffcc55", "M 100 100 L 900 900 Z"]
    collinear_curve = ["#000000", "M 100 700 Q 200 700 300 700 C 800 700 200 700 100 700 Z"]
    for role in empty_roles:
        adapter.art[role] = [line] if len(empty_roles) == 3 else [line, collinear_curve]

    failed = runner.invoke(main, ["tick", video.name])

    assert failed.exit_code == 1, failed.output
    assert "art-shapes did not pass" in failed.output
    assert empty_roles[0] in failed.output
    assert not (video / "artifacts/illustrate").exists()
    assert not (video / "artifacts/style").exists()

    # Controls can enclose area even when the endpoints alone do not.
    fillings = {
        "hook": "M 100 100 Q 500 900 900 100 Z",
        "mechanism": "M 100 100 C 900 100 500 900 100 100 Z",
        "payoff": "M 100 100 L 900 900 L 100 900 L 900 100 Z",
    }
    adapter.art = {role: [line, ["#5533cc", path]] for role, path in fillings.items()}
    repaired = runner.invoke(main, ["tick", video.name])

    assert repaired.exit_code == 0, repaired.output
    assert "Waiting for gate 'style'" in repaired.output
    for role, path in fillings.items():
        frame = (video / f"artifacts/style/{role}.svg").read_text()
        assert f'<path fill="#5533cc" d="{path}"/>' in frame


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


def test_gate_show_preserves_spaces_and_escapes_control_characters(script_video):
    runner, adapter, _ = script_video
    adapter.script = SCRIPT.replace("cold glass", "cold\u00a0glass\x1b[31m")
    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output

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


@pytest.fixture(params=["short", "long"])
def script_video(channel, tmp_path, monkeypatch, request):
    positioning = channel / "g1/positioning.yaml"
    draft = positioning.read_bytes().replace(b"English", b"Vietnamese")
    if request.param == "long":
        draft = draft.replace(b"[short]", b"[short, long]").replace(b"YouTube Shorts", b"YouTube")
    positioning.write_bytes(draft)
    revision = sha256(draft).hexdigest()
    approved = CliRunner().invoke(main, ["g1", "approve", revision, "--by", "Demo Owner"])
    assert approved.exit_code == 0, approved.output
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False, video_format=request.param)
    adapter.script = """\
## Narration
Hơi nước ngưng tụ. [C1]

## Sources
- [C1] [Sự ngưng tụ](https://example.org/condensation) — Mục về sự ngưng tụ
"""
    return runner, adapter, request.param


@pytest.mark.parametrize(
    ("narration", "error"),
    [
        (" \n[C1]", "Narration must contain spoken text, not just claim markers."),
        (". [C1]", "Narration must contain spoken text, not just claim markers."),
        ("<!-- ghi chú --> [C1]", "Narration must contain spoken text, not just claim markers."),
        ("<!-- ghi chú\nnhiều dòng --> [C1]", "Narration must contain spoken text, not just claim markers."),
        ("1) [C1]", "Narration must contain spoken text, not just claim markers."),
        (
            "**word** here. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "The glass is cold**er** now. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "The water is **cold**er now. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "The glass is **very *cold*** now. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "_word_ here. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "*word* here. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "The measured value is *3*(2) volts. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "__two\nwords__ here. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        ("[note]: /draft\n\n[C1]", "Narration cannot contain Markdown reference definitions."),
        (
            "Water condenses on [cold glass]. [C1]\n\n[cold\nglass]: https://example.org/diagram",
            "Narration cannot contain Markdown reference definitions.",
        ),
        (
            "Water condenses on [cold glass]. [C1]\n\n- [cold\n  glass]: https://example.org/diagram",
            "Narration cannot contain Markdown reference definitions.",
        ),
        ("```\nHơi nước ngưng tụ. [C1]", "Expected exactly two sections: '## Narration' and '## Sources'."),
        ("<br> [C1]", "Narration must be plain text with claim markers, not HTML or inline Markdown."),
        (
            "<input disabled> [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        ("Gió<br>nhẹ. [C1]", "Narration must be plain text with claim markers, not HTML or inline Markdown."),
        (
            "Gió<a href=https://example.org>nhẹ. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "Gió<a href=https://example.org data-nhãn=x>nhẹ. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "Gió<https://example.org>nhẹ. [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\n- - ## Extra",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "- Hơi nước ngưng tụ. [C1]\n  ===",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\n<![CDATA[",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "![](https://example.org/diagram) [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "[](https://example.org/diagram) [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "![A [diagram]](https://example.org/diagram) [C1]",
            "Narration must be plain text with claim markers, not HTML or inline Markdown.",
        ),
        (
            "Có 2 giọt<!-- ghi\nchú --> [C1].",
            "Numeric claim without a claim ID on narration line 1.",
        ),
        (
            "Có 2 giọt.<!-- ghi chú. -->Nước ngưng tụ. [C1]",
            "Numeric claim without a claim ID on narration line 1.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\n# Thông tin thêm\nMột đoạn khác.",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\n## Thông tin thêm\nMột đoạn khác.",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\n  ##\tThông tin thêm\nMột đoạn khác.",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\nThông tin thêm\n----------\nMột đoạn khác.",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\nThông tin thêm\n==========\nMột đoạn khác.",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Thông tin thêm\n2) Hơi nước ngưng tụ. [C1]\n---",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C1]\n\n-\nThông tin thêm\n===",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
    ],
    ids=[
        "marker-only",
        "punctuation-only",
        "comment-only",
        "multiline-comment-only",
        "list-label-only",
        "double-asterisk-emphasis",
        "in-word-bold",
        "bold-before-word-suffix",
        "nested-emphasis-combined-closer",
        "underscore-emphasis",
        "asterisk-emphasis",
        "numeric-emphasis-before-parentheses",
        "wrapped-double-underscore-emphasis",
        "reference-only",
        "multiline-reference",
        "multiline-reference-in-list-item",
        "fenced-sources",
        "html-only",
        "standalone-tag-with-bare-attribute",
        "html-between-words",
        "html-with-attribute",
        "html-with-unicode-attribute",
        "autolink-between-words",
        "nested-list-heading",
        "nested-setext-heading",
        "unclosed-html-block",
        "empty-alt-image",
        "empty-label-link",
        "nested-image-label",
        "marker-on-line-after-comment",
        "comment-separated-number",
        "level-one-heading",
        "extra-heading",
        "indented-heading",
        "underlined-heading",
        "underlined-level-one-heading",
        "underlined-ordered-continuation",
        "underlined-heading-after-empty-list-item",
    ],
)
def test_science_scripts_reject_invalid_structure_before_promoting(channel, script_video, narration, error):
    runner, adapter, _ = script_video
    adapter.script = adapter.script.replace("Hơi nước ngưng tụ. [C1]", narration)

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert not (channel / "videos/cold-glass/artifacts/script/script.md").exists(), tick.output
    assert tick.exit_code == 1, tick.output
    assert error in tick.output


@pytest.mark.parametrize(
    ("narration", "suffix", "error"),
    [
        (
            "<!-- ghi chú [C1]",
            " -->",
            "Expected exactly two sections: '## Narration' and '## Sources'.",
        ),
        (
            "Hơi nước ngưng tụ. [C<!-- ghi chú -->1]",
            "",
            "Mark factual claims in the narration with [C1], [C2], and so on.",
        ),
    ],
    ids=["hidden-sources", "split-marker"],
)
def test_science_scripts_cannot_use_commented_sections_or_markers(
    channel, script_video, narration, suffix, error
):
    runner, adapter, _ = script_video
    adapter.script = adapter.script.rstrip().replace("Hơi nước ngưng tụ. [C1]", narration) + suffix + "\n"

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 1, tick.output
    assert error in tick.output
    assert not (channel / "videos/cold-glass/artifacts/script/script.md").exists(), tick.output


@pytest.mark.parametrize(
    "narration",
    [
        "Hơi nước ngưng tụ. [C1]",
        "Hơi nước ngưng tụ. [C1]\n<!--\n# Thông tin thêm\n-->",
        "Hơi nước ngưng tụ. [C1]\n#<!-- ghi chú --># Thông tin thêm",
        "- Hơi nước ngưng tụ. [C1]\n---",
        "- <!-- ghi chú --> Hơi nước ngưng tụ. [C1]\n---",
        "1) Hơi nước ngưng tụ. [C1]\n---",
        "Hơi nước ngưng tụ. [C1]\n- Xem thêm bên dưới.\n---",
        "Quan sát chiếc ly lạnh.\n\n2) Hơi nước ngưng tụ. [C1]\n---",
        "Khi p < q, nước [lỏng] vẫn chuyển động — đúng không? [C1]",
        "Khi p<q, nước [lỏng] vẫn chuyển động — đúng không? [C1]",
        "Khi p<q, còn r>s. [C1]",
        "Ta có p<q và r>s. [C1]",
        "Values lie in (0,1]. [C1]",
        "- [ marks an included left endpoint.\n- ]: this is the corresponding right-end mark. [C1]",
        "- The expression 5 * 3 is a product. [C1]\n- The example identifier is snake_case.",
        "The product is 5 *(-3)*(-2). [C1]",
        "The product is 5 *(0.5)*(-2). [C1]",
    ],
    ids=[
        "plain",
        "commented-heading",
        "split-heading",
        "bullet-before-rule",
        "comment-at-start-of-bullet",
        "ordered-item-before-rule",
        "bullet-interrupts-paragraph",
        "ordered-item-after-blank",
        "literal-science-prose",
        "compact-comparison",
        "paired-compact-comparisons",
        "ambiguous-tag-comparisons",
        "half-open-interval",
        "literal-brackets-in-sibling-items",
        "literal-asterisk-and-underscore",
        "literal-parenthesized-product",
        "literal-parenthesized-decimal-product",
    ],
)
def test_science_scripts_allow_more_than_one_source_for_a_claim(channel, script_video, narration):
    runner, adapter, _ = script_video
    adapter.script = adapter.script.replace("Hơi nước ngưng tụ. [C1]", narration)
    adapter.script += "- [C1] [Hơi nước](https://example.org/vapor) — Mục về vòng tuần hoàn nước\n"

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output
    assert (channel / "videos/cold-glass/artifacts/script/script.md").read_text() == adapter.script


@pytest.mark.parametrize(
    ("narration", "spoken"),
    [
        (NARRATION.replace("Hơi nước", "<!--\n## Sources\n-->\nHơi nước") + " [C1]", NARRATION),
        (
            NARRATION.replace("Nước ngưng tụ thành giọt.", "Trong ly có 2 giọt[C1]."),
            NARRATION.replace("Nước ngưng tụ thành giọt.", "Trong ly có 2 giọt."),
        ),
        (
            NARRATION.replace("Nước ngưng tụ thành giọt.", "Trong ly có 2 giọt [C1]."),
            NARRATION.replace("Nước ngưng tụ thành giọt.", "Trong ly có 2 giọt."),
        ),
        (
            "Vì sao ly lạnh bị ướt? Trong ly có 2 giọt.[C1]“Nước ngưng tụ.”",
            "Vì sao ly lạnh bị ướt? Trong ly có 2 giọt. “Nước ngưng tụ.”",
        ),
        (
            "Vì sao ly lạnh bị ướt? Trong ly có 2 giọt<!-- ghi chú -->. [C1]",
            "Vì sao ly lạnh bị ướt? Trong ly có 2 giọt.",
        ),
        (
            "Vì sao ly lạnh bị ướt? Trong ly có 2 giọt [C1]<!-- ghi\nchú -->.",
            "Vì sao ly lạnh bị ướt? Trong ly có 2 giọt.",
        ),
    ],
    ids=[
        "commented_sources_heading",
        "attached-marker",
        "spaced-marker",
        "opening-quote",
        "comment-before-stop",
        "multiline-comment-before-stop",
    ],
)
def test_science_plan_keeps_spoken_text(channel, script_video, tmp_path, monkeypatch, narration, spoken):
    runner, adapter, video_format = script_video
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, narration)
    add_take(video, tmp_path, seconds=150 if video_format == "long" else 6, video_format=video_format)
    stub_whisper(tmp_path, monkeypatch, spoken)

    tick = runner.invoke(main, ["tick", video.name])
    captions = video / "artifacts/plan/captions.srt"
    assert captions.is_file(), tick.output
    assert caption_text(captions.read_text().strip().split("\n\n")) == spoken


def test_citation_check_edits_do_not_make_a_plan_stale(channel, recorded_short, tmp_path, monkeypatch):
    runner, _, video, _ = recorded_short
    add_take(video, tmp_path)
    stub_whisper(tmp_path, monkeypatch, NARRATION)
    tick = runner.invoke(main, ["tick", video.name])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'style'" in tick.output

    checker = channel / "packs/science-shorts/check_citations.py"
    with checker.open("a") as script:
        script.write("\n# Checker-only update.\n")

    status = runner.invoke(main, ["status", video.name])
    assert status.exit_code == 0, status.output
    assert "plan: complete" in status.output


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
