import json
from dataclasses import dataclass

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import set_max_retries, start_video

from reel.agents import AGENT_ADAPTERS
from reel.cli import main
from reel.video import VideoState

MAKER_REASONING = "MAKER-REASONING: the hook is weak, hide it"


@dataclass(frozen=True)
class ReviewRun:
    prompt: str
    context: dict
    scratch_files: list[str]
    copies: dict[str, str]


class ReviewAdapter:
    """The maker uses model "maker"; every other model reviews."""

    def __init__(self, video):
        self.video = video
        self.calls = []
        self.reviews = []
        self.tamper = None
        self.mode = "pass"

    def run(self, model, prompt, work, log, lock_fd):
        self.calls.append(model)
        if model == "maker":
            log.write(f"{MAKER_REASONING}\n")
            (work / "script.md").write_text("A script about rain.\n")
            return 0
        scratch = work.parent
        context_json = prompt.split("Stage context (JSON):\n", 1)[1]
        context = json.loads(context_json.split("\n\nChannel identity", 1)[0])
        files = sorted(path.relative_to(scratch).as_posix() for path in scratch.rglob("*") if path.is_file())
        copies = {name: (scratch / name).read_text() for name in files}
        self.reviews.append(ReviewRun(prompt, context, files, copies))
        # Editing its own copy is allowed: it is not the official artifact.
        (scratch / "inputs/script/script.md").write_text("reviewer scribbles\n")
        if self.tamper is not None:
            self.tamper(self.video)
        if self.mode == "blocked":
            (work / "BLOCKED.md").write_text("Cannot judge.\n")
        if self.mode != "missing":
            (work / "review.json").write_text('{"defects": []}\n')
        return 3 if self.mode == "exit" else 0


def maker_stage():
    return {
        "id": "write",
        "executor": "agent",
        "agent": "codex",
        "model": "maker",
        "prompt": "write.md",
        "gate": "script-review",
        "review": "check-script",
        "needs": ["brief"],
        "produces": {"script": {"path": "script.md"}},
    }


def reviewer_stage():
    return {
        "id": "check-script",
        "executor": "agent",
        "agent": "codex",
        "model": "reviewer",
        "prompt": "review.md",
        "rubric": {"criteria": "rubric.md", "severities": "severities.yaml"},
        "uses": ["rubric.md", "severities.yaml"],
        "needs": ["script"],
        "produces": {"review": {"path": "review.json"}},
    }


def finish_stage():
    return {
        "id": "finish",
        "executor": "command",
        "command": [
            "sh",
            "-c",
            'cp "$(dirname "$REEL_BRIEF")/artifacts/write/script.md" "$REEL_STAGING/final.md"',
        ],
        "needs": ["script"],
        "produces": {"final": {"path": "final.md"}},
    }


def write_pack(channel, stages):
    pack = channel / "packs" / "demo"
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"text": {"stages": stages}}}))


@pytest.fixture
def review_pack(channel):
    pack = channel / "packs" / "demo"
    (pack / "write.md").write_text("Write a script.\n")
    (pack / "review.md").write_text("Review the script.\n")
    (pack / "rubric.md").write_text("Flag factual errors.\n")
    (pack / "severities.yaml").write_text("severities:\n  factual-error: blocker\n  typo: minor\n")
    write_pack(channel, [maker_stage(), reviewer_stage(), finish_stage()])
    return pack


@pytest.fixture
def adapter(channel, monkeypatch):
    scripted = ReviewAdapter(channel / "videos/rain")
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", scripted)
    return scripted


def status_lines(runner):
    result = runner.invoke(main, ["status", "rain"])
    assert result.exit_code == 0, result.output
    return dict(line.split(": ", 1) for line in result.output.splitlines() if ": " in line)


def shown_revision(runner):
    result = runner.invoke(main, ["gate", "show", "rain"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    return next(line.removeprefix("Revision: ") for line in lines if line.startswith("Revision: "))


def test_reviewer_runs_before_the_gate_on_copies_of_its_inputs(channel, tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker", "reviewer"]
    assert not (video / "artifacts/finish").exists()

    [review] = adapter.reviews
    assert review.scratch_files == [
        "inputs/brief/brief.md",
        "inputs/script/script.md",
        "pack/rubric.md",
        "pack/severities.yaml",
    ]
    assert review.copies["inputs/script/script.md"] == "A script about rain.\n"
    assert review.copies["inputs/brief/brief.md"] == "Make a scene about rain.\n"
    assert review.copies["pack/severities.yaml"].startswith("severities:")
    assert set(review.context["inputs"]) == {"brief", "script"}
    assert review.context["rubric"] == {
        "criteria": review.context["uses"]["rubric.md"],
        "severities": review.context["uses"]["severities.yaml"],
    }
    for path in [*review.context["inputs"].values(), *review.context["uses"].values()]:
        assert "/.staging/check-script-" in path
    assert str(video / "artifacts") not in review.prompt
    assert MAKER_REASONING not in review.prompt
    assert "Channel identity" in review.prompt
    assert all(MAKER_REASONING not in text for text in review.copies.values())
    assert not any(name.endswith((".log", "BLOCKED.md")) for name in review.scratch_files)

    assert (video / "artifacts/write/script.md").read_text() == "A script about rain.\n"
    assert (video / "artifacts/check-script/review.json").is_file()
    lines = status_lines(runner)
    assert lines["check-script"] == "complete"
    assert lines["script-review (write)"] == "waiting"

    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    finished = runner.invoke(main, ["tick", "rain"])
    assert finished.exit_code == 0, finished.output
    assert "is complete" in finished.output
    assert adapter.calls == ["maker", "reviewer"]
    assert (video / "artifacts/finish/final.md").read_text() == "A script about rain.\n"


def test_reviewer_that_edits_an_official_artifact_fails_and_the_gate_stays_closed(
    channel, tmp_path, review_pack, adapter
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    def tamper(video):
        (video / "artifacts/write/script.md").write_text("A flawless script.\n")

    adapter.tamper = tamper
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert "Stage 'check-script' failed" in result.output
    assert "artifacts/write/script.md" in result.output
    assert (video / "artifacts/write/script.md").read_text() == "A script about rain.\n"
    assert not (video / "artifacts/check-script").exists()
    state = VideoState.load(video)
    assert state.stages["check-script"].status == "failed"
    assert state.stages["check-script"].failures == 1
    assert status_lines(runner)["script-review (write)"] == "upcoming"
    assert runner.invoke(main, ["gate", "show", "rain"]).exit_code == 1

    adapter.tamper = None
    honest = runner.invoke(main, ["tick", "rain"])
    assert honest.exit_code == 0, honest.output
    assert "Waiting for gate 'script-review'" in honest.output
    assert adapter.calls == ["maker", "reviewer", "reviewer"]


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("exit", "exited with status 3"),
        ("blocked", "Agent reported a blocker"),
        ("missing", "Missing artifact 'review'"),
    ],
)
def test_failed_reviewer_counts_as_a_failure_and_never_opens_the_gate(
    channel, tmp_path, review_pack, adapter, mode, message
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    adapter.mode = mode

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert message in failed.output
    assert "retries exhausted" in failed.output
    state = VideoState.load(video)
    assert state.stages["check-script"].status == "failed"
    assert state.stages["check-script"].failures == 1
    assert not (video / "artifacts/check-script").exists()
    assert status_lines(runner)["script-review (write)"] == "upcoming"

    exhausted = runner.invoke(main, ["tick", "rain"])
    assert exhausted.exit_code == 1
    assert "Stage 'check-script' retries exhausted" in exhausted.output
    assert adapter.calls == ["maker", "reviewer"]
    assert runner.invoke(main, ["gate", "show", "rain"]).exit_code == 1


def test_rubric_or_reviewer_model_changes_rerun_only_the_reviewer(channel, tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    (review_pack / "rubric.md").write_text("Flag factual errors and weak hooks.\n")
    lines = status_lines(runner)
    assert lines["write"] == "complete"
    assert lines["check-script"] == "stale"
    assert lines["script-review (write)"] == "upcoming"
    rerun = runner.invoke(main, ["tick", "rain"])
    assert rerun.exit_code == 0, rerun.output
    assert "Waiting for gate 'script-review'" in rerun.output
    assert adapter.calls == ["maker", "reviewer"] + ["reviewer"]

    (review_pack / "severities.yaml").write_text("severities:\n  factual-error: major\n")
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    stages = [maker_stage(), reviewer_stage(), finish_stage()]
    stages[1]["model"] = "second-reviewer"
    write_pack(channel, stages)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert adapter.calls == ["maker", "reviewer", "reviewer", "reviewer", "second-reviewer"]

    unchanged = runner.invoke(main, ["tick", "rain"])
    assert unchanged.exit_code == 0, unchanged.output
    assert adapter.calls[-1] == "second-reviewer"
    assert len(adapter.calls) == 5


def add_command_stage(stages, stage_id, artifact, path):
    stages.insert(
        0,
        {
            "id": stage_id,
            "executor": "command",
            "command": ["true"],
            "produces": {artifact: {"path": path}},
        },
    )
    stages[1]["needs"].append(artifact)
    stages[2]["needs"].append(artifact)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("same_pair", "must use a different agent or model than stage 'write'"),
        ("no_rubric", "Review stage 'check-script' has no rubric"),
        ("missing_rubric_file", "uses missing or invalid file 'rubric.md'"),
        ("no_severities_table", "has no severities table in 'severities.yaml'"),
        ("rubric_not_used", "must list its rubric file 'rubric.md' in uses"),
        ("needs_log", "cannot read a log or BLOCKED.md: 'log'"),
        ("needs_blocked", "cannot read a log or BLOCKED.md: 'notes'"),
        ("needs_review", "Stage 'finish' needs review artifact 'review'"),
        ("ungated", "Stage 'write' declares review 'check-script' but has no gate"),
        ("unknown", "Stage 'write' declares unknown review stage 'nobody'"),
        ("unattached", "Review stage 'check-script' is not named by any stage's review"),
        ("not_reviewing", "Review stage 'check-script' must read an artifact of stage 'write'"),
        ("command_reviewer", "Review stage 'check-script' has no rubric"),
    ],
)
def test_check_rejects_invalid_reviews(channel, review_pack, change, message):
    stages = [maker_stage(), reviewer_stage(), finish_stage()]
    maker, reviewer, finish = stages
    if change == "same_pair":
        reviewer["model"] = "maker"
    elif change == "no_rubric":
        del reviewer["rubric"]
    elif change == "missing_rubric_file":
        (review_pack / "rubric.md").unlink()
    elif change == "no_severities_table":
        (review_pack / "severities.yaml").write_text("codes:\n  typo: minor\n")
    elif change == "rubric_not_used":
        reviewer["uses"] = ["severities.yaml"]
    elif change == "needs_log":
        add_command_stage(stages, "notes", "log", "write.log")
    elif change == "needs_blocked":
        add_command_stage(stages, "notes", "notes", "notes/BLOCKED.md")
    elif change == "needs_review":
        finish["needs"].append("review")
    elif change == "ungated":
        del maker["gate"]
    elif change == "unknown":
        maker["review"] = "nobody"
    elif change == "unattached":
        del maker["review"]
    elif change == "not_reviewing":
        reviewer["needs"] = ["brief"]
    else:
        stages[1] = {
            "id": "check-script",
            "executor": "command",
            "command": ["true"],
            "needs": ["script"],
            "produces": {"review": {"path": "review.json"}},
        }
    write_pack(channel, stages)

    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1, result.output
    assert message in result.output


def test_check_accepts_a_review_and_a_different_agent_model_pair(channel, review_pack):
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 0, result.output
