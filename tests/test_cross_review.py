import json
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from ctypes import CDLL, byref, c_int
from dataclasses import dataclass
from errno import EMFILE, ENFILE, ENOENT
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic, sleep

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

from reel import agents, integrity, stage_environment
from reel import cross_review as cross_review_module
from reel import video as video_module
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


def clear_review(number, copies):
    return {"defects": []}


class ReviewAdapter:
    """The maker uses model "maker"; every other model reviews.

    `drafts` are the maker's successive scripts (the last one repeats), and
    `review_for(number, copies)` returns the reviewer's file for its n-th run,
    counted from 1, as a dict or raw text.
    """

    def __init__(self, video):
        self.video = video
        self.calls = []
        self.reviews = []
        self.maker_prompts = []
        self.tamper = None
        self.mode = "pass"
        self.maker_exit = 0
        self.notes = None
        self.drafts = ["A script about rain.\n"]
        self.review_for = clear_review

    def run(self, model, prompt, work, log, lock_fd):
        self.calls.append(model)
        if model == "maker":
            log.write(f"{MAKER_REASONING}\n")
            draft = self.drafts[min(len(self.maker_prompts), len(self.drafts) - 1)]
            self.maker_prompts.append(prompt)
            (work / "script.md").write_text(draft)
            if self.notes is not None:
                (work / "notes.md").write_text(self.notes)
            return self.maker_exit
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
            review = self.review_for(len(self.reviews), copies)
            (work / "review.json").write_text(review if isinstance(review, str) else json.dumps(review))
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
    (pack / "severities.yaml").write_text(
        "severities:\n  factual-error: blocker\n  weak-hook: major\n  typo: minor\nrequired: [sources]\n"
    )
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
    assert "Cross-review: clear" in gate_output(runner)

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
def test_failed_reviewer_counts_as_a_failure_and_never_passes(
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

    # Past its retries the owner decides at the gate, which records why.
    exhausted = runner.invoke(main, ["tick", "rain"])
    assert exhausted.exit_code == 0, exhausted.output
    assert "Waiting for gate 'script-review'" in exhausted.output
    assert adapter.calls == ["maker", "reviewer"]
    assert cross_review(channel).escalation == "reviewer_failed"
    assert status_lines(runner)["check-script"].startswith("failed")
    assert runner.invoke(main, ["gate", "show", "rain"]).exit_code == 0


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
        ("foreach_maker", "Reviewed stage 'write' cannot use foreach or needs_collections"),
        ("collection_maker", "Reviewed stage 'write' cannot use foreach or needs_collections"),
        ("collection_reviewer", "Review stage 'check-script' cannot use foreach or needs_collections"),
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
    elif change == "foreach_maker":
        add_command_stage(stages, "plan", "scenes", "scenes.yaml")
        maker["needs"].remove("scenes")
        maker["foreach"] = {"artifact": "scenes", "format": "yaml"}
    elif change in {"collection_maker", "collection_reviewer"}:
        add_command_stage(stages, "plan", "scenes", "scenes.yaml")
        stages.insert(
            1,
            {
                "id": "render",
                "executor": "command",
                "command": ["true"],
                "foreach": {"artifact": "scenes", "format": "yaml"},
                "produces": {"clip": {"path": "clip.txt"}},
            },
        )
        (maker if change == "collection_maker" else reviewer)["needs_collections"] = ["clip"]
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


@pytest.fixture
def omp_review(channel, review_pack, tmp_path, monkeypatch, adapter):
    reviewer = dict(reviewer_stage(), agent="omp", model="openai-codex/gpt-6.2-sol")
    write_pack(channel, [maker_stage(), reviewer, finish_stage()])
    runner = CliRunner()
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    start_video(tmp_path, runner)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-review")
    return runner


def install_omp(tmp_path, response):
    cli = tmp_path / "omp"
    cli.write_text(
        f"""#!{sys.executable}
import os, sys
args = set(sys.argv[1:])
assert '--model=openai-codex/gpt-6.2-sol' in args
assert {{'--print', '--no-session', '--no-tools', '--no-extensions', '--no-skills',
        '--no-context-files', '--no-rules'}} <= args
assert not any(arg.startswith(('--tools', '--auto-approve')) for arg in args)
assert os.environ['REEL_IN_STAGE'] == '1' and 'OPENAI_API_KEY' not in os.environ
prompt = sys.stdin.read()
assert {MAKER_REASONING!r} not in prompt and {str(tmp_path)!r} not in prompt
assert all(text in prompt for text in ('Review the script.', 'Flag factual errors.',
    'factual-error: blocker', 'Make a scene about rain.', 'Channel identity'))
{response}
"""
    )
    cli.chmod(0o755)


@pytest.mark.parametrize(
    ("model", "message"),
    [
        ("openai/gpt-6.2-sol", "openai-codex/<model>"),
        ("openai-codex/", "openai-codex/<model>"),
        ("openai-codex/gpt bad", "invalid model"),
        ("openai-codex/gpt\x01bad", "invalid model"),
    ],
)
def test_omp_rejects_invalid_subscription_model(channel, review_pack, model, message):
    write_pack(channel, [maker_stage(), dict(reviewer_stage(), agent="omp", model=model)])
    checked = CliRunner().invoke(main, ["check"])
    assert checked.exit_code != 0
    assert message in checked.output


@pytest.fixture
def omp_dispatch_marker(tmp_path):
    marker = tmp_path / "dispatched"
    cli = tmp_path / "omp"
    cli.write_text(f"#!{sys.executable}\nopen({str(marker)!r}, 'w').close()\n")
    cli.chmod(0o755)
    return marker


def test_omp_rejects_changed_prompt_also_declared_in_uses(
    channel, tmp_path, omp_review, omp_dispatch_marker, review_pack, adapter, monkeypatch
):
    reviewer = dict(reviewer_stage(), agent="omp", model="openai-codex/gpt-6.2-sol")
    reviewer["uses"].append("review.md")
    write_pack(channel, [maker_stage(), reviewer, finish_stage()])
    make = adapter.run

    def edit_prompt_during_maker(*args, **kwargs):
        (review_pack / "review.md").write_text("Review the script. Check every claim.")
        return make(*args, **kwargs)

    monkeypatch.setattr(adapter, "run", edit_prompt_during_maker)
    failed = omp_review.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Review prompt changed" in failed.output
    assert not omp_dispatch_marker.exists()
    assert not (adapter.video / "artifacts/check-script").exists()

    # Reloading the pipeline captures the new prompt for both locations.
    install_omp(
        tmp_path,
        """import json
context = json.loads(prompt.split('Stage context (JSON):')[1].split('Channel identity')[0])
assert context['uses']['review.md'] == 'Review the script. Check every claim.'
assert prompt.split('Pack prompt:')[1].strip() == context['uses']['review.md']
print('{"defects":[]}')""",
    )
    retried = omp_review.invoke(main, ["tick", "rain"])
    assert retried.exit_code == 0, retried.output
    assert "Cross-review: clear" in gate_output(omp_review)


@pytest.mark.parametrize("failure", ["filename", EMFILE, ENFILE])
def test_omp_reports_directory_read_failure_before_dispatch(
    channel, omp_review, omp_dispatch_marker, adapter, monkeypatch, failure
):
    # Simulate a surrogate-escaped POSIX name even on filesystems that require UTF-8.
    invalid_name = os.fsdecode(b"part-\xff.md")

    def supply_directory(model, prompt, work, log, lock_fd):
        source = work / "script.md"
        source.mkdir()
        (source / "part.md").write_text("Synthetic scene.")
        return 0

    def directory_names(fd):
        names = os.listdir(fd)
        return [invalid_name] if failure == "filename" and names == ["part.md"] else names

    def open_child(name, flags, *, dir_fd):
        if name == invalid_name:
            name = "part.md"
        elif name == "part.md":
            raise OSError(failure, os.strerror(failure), name)
        return os.open(name, flags, dir_fd=dir_fd)

    monkeypatch.setattr(adapter, "run", supply_directory)
    monkeypatch.setattr(integrity, "listdir", directory_names)
    monkeypatch.setattr(integrity, "open_fd", open_child)
    failed = omp_review.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert isinstance(failed.exception, SystemExit), failed.exception
    assert "Error: Stage 'check-script' failed" in failed.output
    expected = "UTF-8 evidence filenames" if failure == "filename" else "file descriptor limit"
    assert expected in failed.output
    assert not omp_dispatch_marker.exists()
    assert not (channel / "videos/rain/artifacts/check-script").exists()


@pytest.mark.parametrize(
    ("change", "diagnostic"),
    [
        ("source-parent", "Cannot copy 'notes.md': invalid directory or symbolic link"),
        ("source-child", "Cannot copy 'script.md': invalid directory or symbolic link at 'nested.md'"),
        ("source-missing", os.strerror(ENOENT)),
        ("source-edit", "Review evidence changed while staging"),
        ("staged-root", "Staged artifact contains a symbolic link: script.md"),
        ("staged-child", "Staged artifact contains a symbolic link: nested.md"),
        ("binary", "OMP requires UTF-8 text evidence: notes.md"),
    ],
)
def test_omp_never_dispatches_changed_or_non_text_evidence(
    tmp_path, channel, omp_review, omp_dispatch_marker, review_pack, monkeypatch, change, diagnostic
):
    reference = review_pack / "reference"
    reference.mkdir()
    (reference / "notes.md").write_bytes(b"\xff" if change == "binary" else b"Notes")
    reviewer = dict(reviewer_stage(), agent="omp", model="openai-codex/gpt-6.2-sol")
    reviewer["uses"].append("reference/notes.md")
    write_pack(channel, [maker_stage(), reviewer, finish_stage()])
    other = tmp_path / "other"
    other.mkdir()
    # Identical bytes must not make following a replaced parent acceptable.
    (other / "notes.md").write_text("Notes")
    original_chmod = Path.chmod

    def change_during_copy(path, mode, **kwargs):
        original_chmod(path, mode, **kwargs)
        if change == "source-child" and path.parts[-3:] == ("inputs", "brief", "brief.md"):
            # After fingerprinting but before the reviewer snapshots the next source.
            source = channel / "videos/rain/artifacts/write/script.md"
            source.unlink()
            source.mkdir()
            (source / "nested.md").symlink_to(other / "notes.md")
        if path.parts[-3:] != ("inputs", "script", "script.md"):
            return
        if change == "source-parent":
            reference.rename(review_pack / "saved")
            reference.symlink_to(other, target_is_directory=True)
        elif change == "source-missing":
            (reference / "notes.md").unlink()
        elif change == "source-edit":
            (reference / "notes.md").write_text("Changed during review")
        elif change == "staged-root":
            path.unlink()
            path.symlink_to(other / "notes.md")
        elif change == "staged-child":
            path.unlink()
            path.mkdir()
            (path / "nested.md").symlink_to(other / "notes.md")

    monkeypatch.setattr(Path, "chmod", change_during_copy)
    failed = omp_review.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert isinstance(failed.exception, SystemExit), failed.exception
    assert "Error: Stage 'check-script' failed" in failed.output
    assert diagnostic in failed.output
    assert not omp_dispatch_marker.exists()
    assert not (channel / "videos/rain/artifacts/check-script").exists()


def test_omp_carries_inline_defects_after_a_repair(tmp_path, omp_review, adapter):
    adapter.drafts = ["A script about rain.", "A corrected script."]
    install_omp(
        tmp_path,
        f"""import json
context = json.loads(prompt.split('Stage context (JSON):')[1].split('Channel identity')[0])
if 'A corrected script.' in prompt:
    [prior] = context['previous_defects']
    assert prior['excerpt'] == 'about rain' and prior['target'] == 'write'
    print({json.dumps({"defects": [defect(status="resolved")]})!r})
else:
    print({json.dumps({"defects": [defect()]})!r})""",
    )
    result = omp_review.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Fix factual-error." in adapter.maker_prompts[-1]
    assert "Cross-review: clear" in gate_output(omp_review)


def test_omp_reviews_changed_evidence_and_routes_blockers(tmp_path, omp_review, adapter, review_pack):
    install_omp(
        tmp_path,
        """assert 'A script about rain.' in prompt
print('{"defects":[]}')""",
    )
    result = omp_review.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Cross-review: clear" in gate_output(omp_review)
    (review_pack / "rubric.md").write_text("Flag factual errors. Check the hook too.")
    install_omp(
        tmp_path,
        f"""assert 'Check the hook too.' in prompt
print({json.dumps({"defects": [defect("typo")]})!r})""",
    )
    rerun = omp_review.invoke(main, ["tick", "rain"])
    assert rerun.exit_code == 0, rerun.output
    assert "Fix typo." in gate_output(omp_review)
    assert len(adapter.maker_prompts) == 1
    install_omp(
        tmp_path,
        f"""assert 'Edited about rain.' in prompt
print({json.dumps({"defects": [defect()]})!r})""",
    )
    (adapter.video / "artifacts/write/script.md").write_text("Edited about rain.")
    adapter.drafts = ["Edited about rain."]
    result = omp_review.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Fix factual-error." in adapter.maker_prompts[-1]
    assert "no_progress" in gate_output(omp_review)


@pytest.mark.parametrize(
    "response",
    [
        None,
        "print('{\"defects\":[]}'); sys.exit(1)",
        "print('quota exhausted', file=sys.stderr); sys.exit(3)",
        "print('login required', file=sys.stderr); sys.exit(2)",
        "print('not JSON')",
        'print(\'{"verdict":"clear"}\')',
        "sys.exit(0)",
    ],
)
def test_omp_failure_never_promotes_a_review(tmp_path, omp_review, adapter, response):
    if response is not None:
        install_omp(tmp_path, response)
    result = omp_review.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    if response is None:
        assert "OMP CLI is unavailable" in result.output
    for diagnostic in ("quota exhausted", "login required"):
        assert diagnostic not in result.output
        assert diagnostic not in (adapter.video / "state.json").read_text()
    assert not (adapter.video / "artifacts/check-script").exists()
    assert status_lines(omp_review)["script-review (write)"] == "upcoming"


def test_omp_cannot_run_a_maker(channel, review_pack):
    write_pack(channel, [dict(maker_stage(), agent="omp"), reviewer_stage()])
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code != 0
    assert "only for text review" in result.output


def test_check_accepts_a_review_and_a_different_agent_model_pair(channel, review_pack):
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 0, result.output


def cross_review(channel):
    return VideoState.load(channel / "videos/rain").gates["script-review"].cross_review


def defect(code="factual-error", excerpt="about rain", **fields):
    return {
        "code": code,
        "location": "line 1",
        "excerpt": excerpt,
        "suggestion": f"Fix {code}.",
        "target": "write",
        **fields,
    }


def previous_defects(copies):
    return json.loads(copies.get("previous-defects.json", "[]"))


def test_blocking_defects_rerun_the_maker_until_the_review_is_clear(channel, tmp_path, review_pack, adapter):
    adapter.drafts = ["A script about rain.\n", "A script about storms.\n"]

    def review_for(number, copies):
        if number == 1:
            return {"defects": [defect(), defect("typo", "script")]}
        return {"defects": [defect(status="resolved"), defect("typo", "script")]}

    adapter.review_for = review_for
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]
    assert "blocking defects" not in adapter.maker_prompts[0]
    rerun_prompt = adapter.maker_prompts[1]
    assert "Reviewer's blocking defects" in rerun_prompt
    assert "Fix factual-error." in rerun_prompt
    # Minor defects are listed for the owner, never sent back.
    assert "Fix typo." not in rerun_prompt
    first, second = adapter.reviews
    assert "previous_defects" not in first.context
    carried = previous_defects(second.copies)
    assert [item["code"] for item in carried] == ["factual-error", "typo"]
    assert second.context["previous_defects"].endswith("/previous-defects.json")
    assert (video / "artifacts/write/script.md").read_text() == "A script about storms.\n"

    record = cross_review(channel)
    assert (record.rounds, record.runs, record.escalation) == (1, 4, None)
    # A clear review ends the run of rounds, so the next review starts afresh.
    assert (record.triggered_by, record.round_pending) == (None, False)
    assert '"cross_review"' in (video / "state.json").read_text()
    assert status_lines(runner)["script-review (write)"] == "waiting"

    again = runner.invoke(main, ["tick", "rain"])
    assert again.exit_code == 0, again.output
    assert len(adapter.calls) == 4
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    record = cross_review(channel)
    assert (record.rounds, record.runs, record.triggered_by, record.acceptances) == (0, 0, None, [])
    finished = runner.invoke(main, ["tick", "rain"])
    assert "is complete" in finished.output, finished.output
    assert len(adapter.calls) == 4


@pytest.mark.parametrize("restates", [False, True])
def test_the_same_verdict_after_a_rerun_stops_with_no_progress(
    channel, tmp_path, review_pack, adapter, restates
):
    if restates:
        adapter.drafts = ["A script about rain.\n", "A script about rain, again.\n"]
    adapter.review_for = lambda number, copies: {"defects": [defect(status="open")]}
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    # An unchanged script keeps the review current, so it is not run again.
    expected = ["maker", "reviewer", "maker"] + (["reviewer"] if restates else [])
    assert adapter.calls == expected
    record = cross_review(channel)
    assert (record.rounds, record.escalation) == (1, "no_progress")

    again = runner.invoke(main, ["tick", "rain"])
    assert again.exit_code == 0, again.output
    assert adapter.calls == expected
    assert cross_review(channel).rounds == 1


def test_new_defects_every_round_stop_at_the_round_cap(channel, tmp_path, review_pack, adapter):
    adapter.drafts = [f"A script about rain, draft {number}.\n" for number in range(1, 9)]

    def review_for(number, copies):
        carried = [{**item, "status": "resolved"} for item in previous_defects(copies)]
        return {"defects": [*carried, defect(excerpt=f"draft {number}")]}

    adapter.review_for = review_for
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker", "reviewer"] * 5
    record = cross_review(channel)
    assert (record.rounds, record.runs, record.escalation) == (4, 10, "round_cap")
    assert status_lines(runner)["script-review (write)"] == "waiting"

    # The old kit recorded the repair cap without persisting the review count.
    video = channel / "videos/rain"
    state_file = video / "state.json"
    state = json.loads(state_file.read_text())
    state["gates"]["script-review"]["cross_review"].pop("reviews", None)
    state_file.write_text(json.dumps(state))
    (video / "artifacts/write/script.md").write_text("An edited draft about rain.\n")

    capped = runner.invoke(main, ["tick", "rain"])
    assert capped.exit_code == 0, capped.output
    assert "Waiting for gate 'script-review'" in capped.output
    assert adapter.calls == ["maker", "reviewer"] * 5
    assert "Review rounds: 4/4, reviews: 5/5, agent runs: 10/12" in gate_output(runner)


def test_cache_failure_preserves_the_last_maker_run(channel, tmp_path, monkeypatch, review_pack, adapter):
    manifest = review_pack / "pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["dependencies"] = {"tool": {"version": "1", "command": ["true"]}}
    pack["pipelines"]["text"]["stages"][0]["dependencies"] = ["tool"]
    manifest.write_text(yaml.safe_dump(pack))
    set_max_retries(channel, 15)
    runner = CliRunner()
    start_video(tmp_path, runner)
    adapter.maker_exit = 5
    for _ in range(11):
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
    assert adapter.calls == ["maker"] * 11
    with monkeypatch.context() as invalid:
        invalid.setenv("REEL_CACHE_DIR", str(channel / "cache"))
        blocked = runner.invoke(main, ["tick", "rain"])
    assert "outside the channel" in blocked.output
    assert cross_review(channel).runs == 11
    adapter.maker_exit = 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert adapter.calls == ["maker"] * 12
    assert cross_review(channel).runs == 12


def test_agent_runs_of_a_gate_cycle_stop_at_the_run_cap(channel, tmp_path, review_pack, adapter):
    set_max_retries(channel, 50)
    adapter.mode = "exit"
    runner = CliRunner()
    start_video(tmp_path, runner)

    for _ in range(20):
        result = runner.invoke(main, ["tick", "rain"])
        if result.exit_code == 0:
            break
        assert "Stage 'check-script' failed" in result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker"] + ["reviewer"] * 11
    record = cross_review(channel)
    assert (record.runs, record.escalation) == (12, "run_cap")
    assert VideoState.load(channel / "videos/rain").stages["check-script"].failures == 11


@pytest.mark.parametrize("item", ["Sources", "soruces", "tone", "weak-hook"])
def test_an_unknown_unjudged_item_needs_owner_action(tmp_path, review_pack, adapter, item):
    adapter.review_for = lambda number, copies: {
        "defects": [],
        "cannot_judge": [{"item": item, "reason": "No access to the sources."}],
    }
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    shown = gate_output(runner)
    assert "Cross-review: waiting for the owner" in shown
    assert f"Cannot judge: {item} (unknown rubric item): No access to the sources." in shown

    args = ["approve", "rain", "script-review", shown_revision(runner)]
    plain = runner.invoke(main, args)
    assert plain.exit_code == 1, plain.output
    assert "has open review issues: cannot_judge" in plain.output
    waived = runner.invoke(main, [*args, "--accept-defects", "--reason", "Checked independently."])
    assert waived.exit_code == 0, waived.output
    assert "Accepted by owner: cannot_judge (Checked independently.)" in gate_output(runner)


def test_promoted_unjudged_review_before_escalation_asks_to_tick(tmp_path, review_pack, adapter):
    adapter.review_for = lambda number, copies: {
        "defects": [],
        "cannot_judge": [{"item": "Sources", "reason": "No access."}],
    }
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    # Restore the persisted checkpoint after promotion but before the gate decision.
    state = VideoState.load(adapter.video)
    state.gates["script-review"].cross_review.escalation = None
    state.save(adapter.video)

    shown = gate_output(runner)
    assert "script-review (write): upcoming" in shown
    assert "Revision: " not in shown
    assert "Cross-review: waiting for the owner" not in shown
    assert "Run reel tick to settle the review." in shown
    assert "Cannot judge: Sources (unknown rubric item): No access." in shown

    ticked = runner.invoke(main, ["tick", "rain"])
    assert ticked.exit_code == 0, ticked.output
    assert "Waiting for gate 'script-review'" in ticked.output
    assert "Cross-review: waiting for the owner" in gate_output(runner)
    assert adapter.calls == ["maker", "reviewer"]


def test_unjudged_review_text_is_escaped_for_terminal_display(tmp_path, review_pack, adapter):
    item = "Sources\nRevision: fake"
    reason = "Không đọc được\x1b[2J\r\nCross-review: clear\u202e\x85"
    adapter.review_for = lambda number, copies: {
        "defects": [],
        "cannot_judge": [{"item": item, "reason": reason}],
    }
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    result = runner.invoke(main, ["gate", "show", "rain", "script-review"], color=True)
    assert result.exit_code == 0, result.output
    assert (
        r"  Cannot judge: Sources\nRevision: fake (unknown rubric item): "
        r"Không đọc được\x1b[2J\r\nCross-review: clear\u202e\x85"
    ) in result.output.splitlines()
    assert not any(char in result.output for char in ("\x1b", "\r", "\u202e", "\x85"))
    review = json.loads((adapter.video / "artifacts/check-script/review.json").read_text())
    assert review["cannot_judge"] == [{"item": item, "reason": reason}]


@pytest.mark.parametrize(
    ("review", "message"),
    [
        ("not json", "not UTF-8 JSON"),
        ({"defects": [], "verdict": "pass"}, "does not match its schema"),
        ({"defects": [defect(foreach="scene-1")]}, "does not match its schema"),
        ({"defects": [defect(excerpt="   ")]}, "does not match its schema"),
        ({"defects": [defect("style")]}, "defect code the rubric does not define: 'style'"),
        ({"defects": [defect(severity="minor")]}, "lowers defect 'factual-error' to minor"),
        ({"defects": [defect(excerpt="about snow")]}, "does not occur in the reviewed artifacts"),
        ({"defects": [defect(target="finish")]}, "targets stage 'finish'"),
        ({"defects": [defect(status="resolved")]}, "which no previous review raised"),
        ({"defects": [defect(), defect(excerpt="about  rain")]}, "repeats defect 'factual-error'"),
        ('{"defects": [], "defects": []}', "repeats a key"),
    ],
)
def test_an_invalid_review_file_fails_the_run_and_is_not_promoted(
    channel, tmp_path, review_pack, adapter, review, message
):
    adapter.review_for = lambda number, copies: review
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert "Stage 'check-script' failed" in result.output
    assert message in result.output
    state = VideoState.load(video)
    assert state.stages["check-script"].status == "failed"
    assert state.stages["check-script"].failures == 1
    assert not (video / "artifacts/check-script").exists()
    assert status_lines(runner)["script-review (write)"] == "upcoming"


@pytest.mark.parametrize(
    ("second", "message"),
    [
        ({"defects": []}, "must mark each previous defect open or resolved: 'factual-error'"),
        (
            {"defects": [defect(status="resolved"), defect("weak-hook", "storms")]},
            "new defect 'weak-hook' at 'line 1' must be a blocker",
        ),
    ],
)
def test_a_later_review_must_carry_its_defects_and_add_only_blockers(
    channel, tmp_path, review_pack, adapter, second, message
):
    adapter.drafts = ["A script about rain.\n", "A script about storms.\n"]
    adapter.review_for = lambda number, copies: {"defects": [defect()]} if number == 1 else second
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert message in result.output
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]
    assert cross_review(channel).rounds == 1
    assert VideoState.load(channel / "videos/rain").stages["check-script"].failures == 1


@pytest.mark.parametrize("moment", ["review_saved", "round_saved"])
def test_an_interrupted_tick_neither_repeats_nor_skips_a_round(
    channel, tmp_path, monkeypatch, review_pack, adapter, moment
):
    adapter.drafts = ["A script about rain.\n", "A script about storms.\n"]
    adapter.review_for = lambda number, copies: (
        {"defects": [defect()]} if number == 1 else {"defects": [defect(status="resolved")]}
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    save = VideoState.save

    def interrupt(state, path):
        save(state, path)
        record = state.gates["script-review"].cross_review if "script-review" in state.gates else None
        rounds = record.rounds if record else 0
        reviewed = state.stages["check-script"].status == "complete" and rounds == 0
        round_started = rounds == 1 and state.stages["write"].status == "pending"
        if (moment == "review_saved" and reviewed) or (moment == "round_saved" and round_started):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt)
        interrupted = runner.invoke(main, ["tick", "rain"])
    assert interrupted.exit_code == 1, interrupted.output
    assert adapter.calls == ["maker", "reviewer"]
    if moment == "review_saved":
        assert "blocking defects open; the stage runs again" in gate_output(runner)

    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]
    record = cross_review(channel)
    assert (record.rounds, record.runs, record.escalation) == (1, 4, None)


def test_a_command_maker_receives_defects_as_a_file(channel, tmp_path, monkeypatch, review_pack, adapter):
    seen = tmp_path / "defects-seen.json"
    monkeypatch.setenv("TEST_DEFECTS", str(seen))
    # A value inherited from the caller's environment never reaches the stage.
    monkeypatch.setenv("REEL_REVIEW_DEFECTS", str(tmp_path / "inherited.json"))
    stages = [maker_stage(), reviewer_stage(), finish_stage()]
    stages[0] = {
        "id": "write",
        "executor": "command",
        "gate": "script-review",
        "review": "check-script",
        "command": [
            "sh",
            "-c",
            'if [ -n "$REEL_REVIEW_DEFECTS" ]; then cp "$REEL_REVIEW_DEFECTS" "$TEST_DEFECTS"; '
            'echo "A script about storms." > "$REEL_STAGING/script.md"; '
            'else echo "A script about rain." > "$REEL_STAGING/script.md"; fi',
        ],
        "needs": ["brief"],
        "produces": {"script": {"path": "script.md"}},
    }
    write_pack(channel, stages)
    adapter.review_for = lambda number, copies: (
        {"defects": [defect()]} if number == 1 else {"defects": [defect(status="resolved")]}
    )
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert [item["code"] for item in json.loads(seen.read_text())] == ["factual-error"]
    assert adapter.calls == ["reviewer", "reviewer"]
    record = cross_review(channel)
    assert (record.rounds, record.runs) == (1, 2)


@pytest.mark.parametrize("change_rubric", [False, True])
def test_command_writer_gets_the_owner_note_only_in_its_rejected_cycle(
    channel, tmp_path, monkeypatch, review_pack, adapter, change_rubric
):
    set_max_retries(channel, 0)
    monkeypatch.setenv("REEL_REJECTION_NOTE_FILE", str(tmp_path / "inherited"))
    writer = {
        "id": "write",
        "executor": "command",
        "gate": "script-review",
        "review": "check-script",
        "needs": ["brief"],
        "produces": {"script": {"path": "script.md"}},
        "command": [
            "sh",
            "-ec",
            """
            if [ -n "$REEL_REJECTION_NOTE_FILE" ]; then
                cat "$REEL_REJECTION_NOTE_FILE" > "$REEL_STAGING/script.md"
                if [ -n "$REEL_REVIEW_DEFECTS" ]; then
                    if [ -n "$TEST_FAIL_REPAIR" ]; then exit 4; fi
                    echo ' Fixed.' >> "$REEL_STAGING/script.md"
                fi
            elif [ -n "$REEL_REVIEW_DEFECTS" ]; then
                exit 3
            else
                echo 'A script about rain.' > "$REEL_STAGING/script.md"
            fi
            """,
        ],
    }
    finish = finish_stage()
    finish["command"][2] = 'test -z "$REEL_REJECTION_NOTE_FILE" && ' + finish["command"][2]
    write_pack(channel, [writer, reviewer_stage(), finish])
    adapter.review_for = lambda number, copies: (
        {"defects": [defect()]} if number <= 2 else {"defects": [defect(status="resolved")]}
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Last repair error: Command exited with status 3" in gate_output(runner)
    script = channel / "videos/rain/artifacts/write/script.md"
    assert script.read_text() == "A script about rain.\n"

    note = "Keep the story about rain."
    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", note]
    )
    assert rejected.exit_code == 0, rejected.output
    monkeypatch.setenv("TEST_FAIL_REPAIR", "1" if change_rubric else "")
    if change_rubric:
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1, failed.output
        assert "Command exited with status 4" in failed.output
        (review_pack / "severities.yaml").write_text("severities:\n  typo: minor\n")
        set_max_retries(channel, 1)
        adapter.review_for = clear_review
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert adapter.reviews[1].copies["inputs/script/script.md"] == note
    assert script.read_text() == (note if change_rubric else f"{note} Fixed.\n")
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    finished = runner.invoke(main, ["tick", "rain"])
    assert finished.exit_code == 0, finished.output
    assert (channel / "videos/rain/artifacts/finish/final.md").read_text() == script.read_text()


def gate_output(runner):
    result = runner.invoke(main, ["gate", "show", "rain", "script-review"])
    assert result.exit_code == 0, result.output
    return result.output


def status_output(runner):
    result = runner.invoke(main, ["status", "rain"])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize(
    "stale_report",
    [None, "intact", "removed", "modified"],
    ids=["reject", "approve_intact", "approve_removed", "approve_modified"],
)
def test_draft_edits_spend_reviews_without_repairs_until_an_owner_decision(
    channel, tmp_path, review_pack, adapter, stale_report
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    script = channel / "videos/rain/artifacts/write/script.md"
    adapter.review_for = lambda number, copies: {
        "defects": [defect("typo", "draft 5")] if number == 5 else []
    }

    for reviews in range(1, 6):
        if reviews > 1:
            script.write_text(f"Edited draft {reviews} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
        assert "Waiting for gate 'script-review'" in tick.output
        shown = gate_output(runner)
        assert "Cross-review: clear" in shown
        counts = f"Review rounds: 0/4, reviews: {reviews}/5, agent runs: {reviews + 1}/12"
        assert counts in shown
        assert counts in status_output(runner)

    assert "Minor defect: [minor] typo at line 1: 'draft 5'" in shown
    script.write_text("Edited draft 6 about rain.\n")
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'script-review'" in tick.output
    assert adapter.calls == ["maker", *(["reviewer"] * 5)]
    shown = gate_output(runner)
    assert "(round_cap)" in shown
    assert "Minor defect" not in shown
    assert "Review rounds: 0/4, reviews: 5/5, agent runs: 6/12" in shown
    revision = shown_revision(runner)
    plain = runner.invoke(main, ["approve", "rain", "script-review", revision])
    assert plain.exit_code == 1
    assert "round_cap" in plain.output

    if stale_report is not None:
        report = adapter.video / "artifacts/check-script/review.json"
        if stale_report == "removed":
            report.unlink()
        elif stale_report == "modified":
            report.write_text('{"defects": []}\n')
        approved = runner.invoke(
            main, ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Checked."]
        )
        assert approved.exit_code == 0, approved.output
        for output in (gate_output(runner), status_output(runner)):
            assert "script-review (write): approved" in output
            assert "Cross-review: not reviewed yet" in output
            assert "Review rounds: 0/4, reviews: 5/5, agent runs: 6/12" in output
            assert "Accepted by owner: round_cap (Checked.)" in output
            assert "Minor defect" not in output
        if stale_report == "intact":
            report.unlink()
        finished = runner.invoke(main, ["tick", "rain"])
        assert finished.exit_code == 0, finished.output
        assert "is complete" in finished.output
        assert adapter.calls == ["maker", *(["reviewer"] * 5)]
        return

    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", revision, "--note", "Restore the original."]
    )
    assert rejected.exit_code == 0, rejected.output
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert adapter.calls[-2:] == ["maker", "reviewer"]
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 2/12" in gate_output(runner)


def test_legacy_upgrade_keeps_a_successful_review_after_a_failed_retry(
    channel, tmp_path, review_pack, adapter
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output

    script.write_text("An edited draft about rain.\n")
    adapter.review_for = lambda number, copies: "not JSON"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "Stage 'check-script' failed" in failed.output

    state_file = video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))
    adapter.review_for = clear_review
    retry = runner.invoke(main, ["tick", "rain"])
    assert retry.exit_code == 0, retry.output
    counts = "Review rounds: 0/4, reviews: 2/5, agent runs: 4/12"
    assert counts in gate_output(runner)
    assert counts in status_output(runner)

    for draft in range(3, 6):
        script.write_text(f"Edited draft {draft} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
        assert "Cross-review: clear" in gate_output(runner)

    script.write_text("Edited draft 6 about rain.\n")
    capped = runner.invoke(main, ["tick", "rain"])
    assert capped.exit_code == 0, capped.output
    assert adapter.calls == ["maker", *(["reviewer"] * 6)]
    shown = gate_output(runner)
    assert "(round_cap)" in shown
    assert "Review rounds: 0/4, reviews: 5/5, agent runs: 7/12" in shown


@pytest.mark.parametrize("repaired", [False, True], ids=["cached_blocker", "later_clear_review"])
def test_legacy_upgrade_after_an_unrelated_maker_run_keeps_only_proven_reviews(
    tmp_path, review_pack, adapter, repaired
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    if repaired:
        adapter.drafts.append("A repaired script about rain.\n")
    adapter.review_for = lambda number, copies: (
        {"defects": [defect()]} if number == 1 else {"defects": [defect(status="resolved")]}
    )
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    assert ("Cross-review: clear" if repaired else "(no_progress)") in gate_output(runner)

    (adapter.video / "brief.md").write_text("Make another scene about rain.\n")
    adapter.review_for = lambda number, copies: "not JSON"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Stage 'check-script' failed" in failed.output

    state_file = adapter.video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))

    count = 2 if repaired else 1
    assert f"Review rounds: 1/4, reviews: {count}/5, agent runs: {count + 4}/12" in gate_output(runner)
    adapter.review_for = clear_review
    retried = runner.invoke(main, ["tick", "rain"])
    assert retried.exit_code == 0, retried.output
    assert "Cross-review: clear" in gate_output(runner)
    assert f"Review rounds: 1/4, reviews: {count + 1}/5, agent runs: {count + 5}/12" in status_output(runner)


@pytest.mark.parametrize("failed_retry", [False, True], ids=["escalated", "failed_retry"])
@pytest.mark.parametrize("blocker", ["resolved", "open"])
def test_legacy_upgrade_counts_a_cannot_judge_review_after_repair(
    channel, tmp_path, review_pack, adapter, failed_retry, blocker
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"
    adapter.drafts.append("A repaired script about rain.\n")
    adapter.review_for = lambda number, copies: (
        {"defects": [defect()]}
        if number == 1
        else {
            "defects": [defect(status=blocker)],
            "cannot_judge": [{"item": "sources", "reason": "No access."}],
        }
    )
    escalated = runner.invoke(main, ["tick", "rain"])
    assert escalated.exit_code == 0, escalated.output
    assert "(cannot_judge)" in gate_output(runner)

    if failed_retry:
        script.write_text("An edited draft about rain.\n")
        adapter.review_for = lambda number, copies: "not JSON"
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
        assert "Stage 'check-script' failed" in failed.output

    state_file = video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))
    adapter.review_for = lambda number, copies: {
        "defects": [defect(status="resolved")] if blocker == "open" and number == 3 + failed_retry else []
    }

    if failed_retry:
        shown = gate_output(runner)
        assert "Review rounds: 1/4, reviews: 2/5, agent runs: 5/12" in shown
        assert "Cannot judge:" not in shown
        report = video / "artifacts/check-script/review.json"
        promoted = report.read_bytes()
        report.write_bytes(promoted + b"\n")
        assert "Review rounds: 1/4, reviews: 1/5, agent runs: 5/12" in gate_output(runner)
        report.write_bytes(promoted)

    for draft in range(3, 6):
        script.write_text(f"Edited draft {draft} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
        runs = draft + 2 + failed_retry
        assert f"Review rounds: 1/4, reviews: {draft}/5, agent runs: {runs}/12" in gate_output(runner)

    script.write_text("Edited draft 6 about rain.\n")
    capped = runner.invoke(main, ["tick", "rain"])
    assert capped.exit_code == 0, capped.output
    assert "(round_cap)" in gate_output(runner)
    assert len(adapter.reviews) == 5 + failed_retry


@pytest.mark.parametrize("cached", [False, True], ids=["later_promotion", "already_counted"])
def test_legacy_upgrade_counts_a_resolved_minor_only_when_it_proves_a_later_review(
    tmp_path, review_pack, adapter, cached
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    adapter.drafts.append("A repaired script about rain in the city.\n")

    def review_for(number, copies):
        if number == 1:
            return {"defects": [defect(), defect("typo", "rain")]}
        resolved_minor = defect("typo", "rain", status="resolved")
        if cached:
            return {"defects": [defect(status="resolved"), resolved_minor, defect(excerpt="the city")]}
        return {"defects": [defect(), resolved_minor]}

    adapter.review_for = review_for
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "(no_progress)" in gate_output(runner)
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"] + (["maker"] if cached else [])

    state_file = adapter.video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))

    counts = (
        "Review rounds: 2/4, reviews: 2/5, agent runs: 5/12"
        if cached
        else "Review rounds: 1/4, reviews: 2/5, agent runs: 4/12"
    )
    assert counts in gate_output(runner)
    assert counts in status_output(runner)


def test_reclassifying_a_cached_legacy_review_does_not_spend_another_review(
    channel, tmp_path, review_pack, adapter
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    adapter.review_for = lambda number, copies: {"defects": [defect()]}
    repaired = runner.invoke(main, ["tick", "rain"])
    assert repaired.exit_code == 0, repaired.output
    assert adapter.calls == ["maker", "reviewer", "maker"]

    # Before #122, an unknown rubric item did not stop this report from
    # triggering a repair. Keep the report that the unchanged repair reused.
    path = video / "artifacts/check-script/review.json"
    report = json.loads(path.read_text())
    report["cannot_judge"] = [{"item": "unlisted", "reason": "No access."}]
    contents = json.dumps(report).encode()
    path.write_bytes(contents)
    state_file = video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state["stages"]["check-script"]["artifacts"]["review"] = sha256(contents).hexdigest()
    state_file.write_text(json.dumps(state))

    # Today's required items cannot prove what the old reviewer was asked.
    rubric = review_pack / "severities.yaml"
    original = rubric.read_text()
    rubric.write_text(original.replace("[sources]", "[sources, unlisted]"))
    assert "Review rounds: 1/4, reviews: 1/5, agent runs: 3/12" in gate_output(runner)
    rubric.write_text(original)

    reclassified = runner.invoke(main, ["tick", "rain"])
    assert reclassified.exit_code == 0, reclassified.output
    assert adapter.calls == ["maker", "reviewer", "maker"]
    shown = gate_output(runner)
    assert "(cannot_judge)" in shown
    assert "Review rounds: 1/4, reviews: 1/5, agent runs: 3/12" in shown

    adapter.review_for = lambda number, copies: {
        "defects": [defect(status="resolved")] if number == 2 else []
    }
    script = video / "artifacts/write/script.md"
    for draft in range(2, 6):
        script.write_text(f"Edited draft {draft} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
        assert "Cross-review: clear" in gate_output(runner)

    script.write_text("Edited draft 6 about rain.\n")
    capped = runner.invoke(main, ["tick", "rain"])
    assert capped.exit_code == 0, capped.output
    assert "(round_cap)" in gate_output(runner)
    assert len(adapter.reviews) == 5


def test_legacy_approval_after_retry_exhaustion_freezes_the_known_review_count(
    channel, tmp_path, review_pack, adapter
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    adapter.review_for = lambda number, copies: {"defects": [defect("typo", "rain")]}
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    assert "Minor defect: [minor] typo" in gate_output(runner)

    (video / "artifacts/write/script.md").write_text("An edited draft about rain.\n")
    adapter.review_for = lambda number, copies: "not JSON"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "retries exhausted" in failed.output
    waiting = runner.invoke(main, ["tick", "rain"])
    assert waiting.exit_code == 0, waiting.output
    assert "(reviewer_failed)" in gate_output(runner)

    state_file = video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))
    counts = "Review rounds: 0/4, reviews: 1/5, agent runs: 3/12"
    shown = gate_output(runner)
    assert "Minor defect" not in shown
    accepted = runner.invoke(
        main,
        ["approve", "rain", "script-review", shown_revision(runner), "--accept-defects", "--reason", "OK."],
    )
    assert accepted.exit_code == 0, accepted.output
    frozen = gate_output(runner)
    assert "script-review (write): approved" in frozen
    assert counts in frozen
    assert counts in shown


def test_legacy_approval_freezes_the_count_from_the_report_restored_by_a_blocking_check(
    channel, tmp_path, review_pack, adapter
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    adapter.drafts.append("A repaired script about rain.\n")
    adapter.review_for = lambda number, copies: (
        {"defects": [defect()]}
        if number == 1
        else {
            "defects": [defect(status="resolved")],
            "cannot_judge": [{"item": "sources", "reason": "No access."}],
        }
    )
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    assert "(cannot_judge)" in gate_output(runner)

    (adapter.video / "artifacts/write/script.md").write_text("Edited draft about rain.\n")
    adapter.review_for = lambda number, copies: "not JSON"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    waiting = runner.invoke(main, ["tick", "rain"])
    assert waiting.exit_code == 0, waiting.output
    assert "(reviewer_failed)" in gate_output(runner)

    state_file = adapter.video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))
    revision = shown_revision(runner)

    report = adapter.video / "artifacts/check-script/review.json"
    (adapter.video / "retained-report.json").write_bytes(report.read_bytes())
    report.unlink()
    assert "Review rounds: 1/4, reviews: 1/5, agent runs: 5/12" in gate_output(runner)
    assert shown_revision(runner) == revision

    # Restore the exact promoted bytes between the two approval inspections.
    (review_pack / "restore.sh").write_text(
        'video="$(dirname "$(dirname "$(dirname "$(dirname "$REEL_ARTIFACT")")")")"\n'
        'cp -- "$video/retained-report.json" "$video/artifacts/check-script/review.json"\n'
    )
    declare_check(review_pack, "pack.yaml", "restore", "script", ["sh", "restore.sh"], uses=["restore.sh"])
    approved = runner.invoke(
        main, ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Checked."]
    )
    assert approved.exit_code == 0, approved.output
    shown = gate_output(runner)
    assert "script-review (write): approved" in shown
    assert "Review rounds: 1/4, reviews: 2/5, agent runs: 5/12" in shown


def remove_legacy_review_counts(video):
    path = video / "state.json"
    state = json.loads(path.read_text())
    record = state["gates"]["script-review"]["cross_review"]
    del record["reviews"], record["approved_counts"]
    path.write_text(json.dumps(state))


@pytest.mark.parametrize("upgrade_after", ["failed_maker", "manual_edit", "chmod", "notes", "new_review"])
def test_legacy_maker_retry_spends_only_reviews_after_approval(
    channel, tmp_path, review_pack, adapter, upgrade_after
):
    if upgrade_after == "notes":
        maker = maker_stage()
        maker["produces"]["notes"] = {"path": "notes.md"}
        adapter.notes = "Private notes.\n"
        write_pack(channel, [maker, reviewer_stage(), finish_stage()])
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    report = adapter.video / "artifacts/check-script/review.json"
    approved_report = report.read_bytes()

    (review_pack / "write.md").write_text("Write a different script.\n")
    adapter.drafts.append("A new script about rain.\n")
    adapter.maker_exit = 5
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "Stage 'write' failed" in failed.output
    assert adapter.calls == ["maker", "reviewer", "maker"]

    script = adapter.video / "artifacts/write/script.md"
    if upgrade_after == "manual_edit":
        script.write_text("An unreviewed edit about rain.\n")
    elif upgrade_after == "chmod":
        script.chmod(script.stat().st_mode ^ 0o100)
    elif upgrade_after == "notes":
        script.with_name("notes.md").write_text("New notes outside reviewer inputs.\n")
    if upgrade_after != "new_review":
        remove_legacy_review_counts(adapter.video)
        assert "Review rounds: 0/4, reviews: 0/5, agent runs: 1/12" in status_output(runner)

    adapter.maker_exit = 0
    retry = runner.invoke(main, ["tick", "rain"])
    assert retry.exit_code == 0, retry.output
    assert adapter.calls == ["maker", "reviewer", "maker", "maker", "reviewer"]
    assert report.read_bytes() == approved_report
    if upgrade_after == "new_review":
        remove_legacy_review_counts(adapter.video)
    counts = "Review rounds: 0/4, reviews: 1/5, agent runs: 3/12"
    assert counts in gate_output(runner)
    if upgrade_after == "new_review":
        assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
        assert counts in gate_output(runner)

    for draft in range(2, 7):
        script.write_text(f"Another draft {draft} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
        shown = gate_output(runner)
        if draft <= 5:
            assert "Cross-review: clear" in shown
            assert f"reviews: {draft}/5, agent runs: {draft + 2}/12" in shown
    assert "(round_cap)" in shown
    assert "reviews: 5/5, agent runs: 7/12" in shown
    assert len(adapter.reviews) == 6  # Approved A plus five new promotions.


def test_legacy_maker_retries_do_not_turn_chmod_into_a_review(channel, tmp_path, review_pack, adapter):
    set_max_retries(channel, 3)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output

    (review_pack / "write.md").write_text("Try another draft.\n")
    adapter.maker_exit = 5
    for _ in range(2):
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
        assert "Stage 'write' failed" in failed.output
    script = adapter.video / "artifacts/write/script.md"
    script.chmod(script.stat().st_mode ^ 0o100)
    remove_legacy_review_counts(adapter.video)
    assert "reviews: 0/5, agent runs: 2/12" in status_output(runner)

    (review_pack / "write.md").write_text("Start a fresh attempt.\n")
    adapter.maker_exit = 0
    adapter.drafts.append("Draft B about rain.\n")
    for number in range(1, 7):
        if number > 1:
            script.write_text(f"New draft {number} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
        shown = gate_output(runner)
        if number <= 5:
            assert "Cross-review: clear" in shown
            assert f"reviews: {number}/5, agent runs: {number + 3}/12" in shown
    assert "(round_cap)" in shown
    assert "reviews: 5/5, agent runs: 8/12" in shown
    assert len(adapter.reviews) == 6


def test_legacy_review_of_an_in_place_edit_counts_after_approval(tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    script = adapter.video / "artifacts/write/script.md"
    script.write_text("A hand-edited script about rain.\n")
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert adapter.calls == ["maker", "reviewer", "reviewer"]
    remove_legacy_review_counts(adapter.video)
    assert "reviews: 1/5, agent runs: 1/12" in gate_output(runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    script.write_text("Another hand-edited script about rain.\n")
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert "reviews: 2/5, agent runs: 2/12" in gate_output(runner)


def test_legacy_maker_retry_keeps_a_new_review_before_a_later_failure(tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output

    prompt = review_pack / "write.md"
    prompt.write_text("Write B.\n")
    adapter.drafts.append("Draft B about rain.\n")
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert "reviews: 1/5, agent runs: 2/12" in gate_output(runner)
    prompt.write_text("Write C.\n")
    adapter.drafts.append("Draft C about rain.\n")
    adapter.maker_exit = 5
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "Stage 'write' failed" in failed.output

    remove_legacy_review_counts(adapter.video)
    assert "reviews: 1/5, agent runs: 3/12" in status_output(runner)
    adapter.maker_exit = 0
    retry = runner.invoke(main, ["tick", "rain"])
    assert retry.exit_code == 0, retry.output
    assert "reviews: 2/5, agent runs: 5/12" in gate_output(runner)


@pytest.mark.parametrize("owner_action", ["approve", "reject"])
def test_legacy_upgrade_does_not_count_a_review_from_before_an_owner_action(
    channel, tmp_path, review_pack, adapter, owner_action
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    options = ["--note", "Revise the draft."] if owner_action == "reject" else []
    decision = runner.invoke(main, [owner_action, "rain", "script-review", shown_revision(runner), *options])
    assert decision.exit_code == 0, decision.output

    adapter.drafts.append("A new draft about rain.\n")
    (video / "brief.md").write_text("Make another scene about rain.\n")
    adapter.review_for = lambda number, copies: "not JSON"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "Stage 'check-script' failed" in failed.output

    state_file = video / "state.json"
    state = json.loads(state_file.read_text())
    record = state["gates"]["script-review"]["cross_review"]
    del record["reviews"]
    record.pop("approved_counts", None)
    state_file.write_text(json.dumps(state))
    adapter.review_for = clear_review
    retry = runner.invoke(main, ["tick", "rain"])
    assert retry.exit_code == 0, retry.output
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 3/12" in gate_output(runner)


@pytest.mark.parametrize("outcome", ["round_cap", "cannot_judge", "changed_rubric"])
def test_the_fifth_success_with_a_blocker_escalates_without_a_repair(
    channel, tmp_path, monkeypatch, review_pack, adapter, outcome
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    script = channel / "videos/rain/artifacts/write/script.md"

    for draft in range(1, 5):
        if draft > 1:
            script.write_text(f"Draft {draft} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output

    findings = {"defects": [defect()]}
    if outcome == "cannot_judge":
        findings["cannot_judge"] = [{"item": "sources", "reason": "No access."}]
    adapter.review_for = lambda number, copies: "not JSON" if number == 5 else findings
    script.write_text("A changed script about rain.\n")
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "Stage 'check-script' failed" in failed.output
    assert "Review rounds: 0/4, reviews: 4/5, agent runs: 6/12" in gate_output(runner)

    save = VideoState.save

    def interrupt(state, path):
        save(state, path)
        if state.stages["check-script"].status == "complete":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt)
        interrupted = runner.invoke(main, ["tick", "rain"])
    assert interrupted.exit_code == 1, interrupted.output
    reason = "cannot_judge" if outcome == "cannot_judge" else "round_cap"
    for output in (gate_output(runner), status_output(runner)):
        assert "Review rounds: 0/4, reviews: 5/5, agent runs: 7/12" in output
        assert f"({reason}). Run reel tick to settle the review." in output
        assert "the stage runs again" not in output

    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'script-review'" in tick.output
    assert adapter.calls == ["maker", *(["reviewer"] * 6)]
    shown = gate_output(runner)
    assert f"({reason})" in shown
    assert "Blocking defect: [blocker] factual-error" in shown
    assert "Review rounds: 0/4, reviews: 5/5, agent runs: 7/12" in shown

    args = ["approve", "rain", "script-review", shown_revision(runner), "--accept-defects", "--reason", "OK."]
    if outcome == "changed_rubric":
        (review_pack / "rubric.md").write_text("Check sources again.\n")
        refused = runner.invoke(main, args)
        assert refused.exit_code == 1, refused.output
        assert "does not match the requested revision" in refused.output
        args[3] = shown_revision(runner)
        waived = runner.invoke(main, args)
        assert waived.exit_code == 0, waived.output
        assert "Accepted by owner: round_cap (OK.)" in gate_output(runner)
        return

    report = adapter.video / "artifacts/check-script/review.json"
    promoted = report.read_bytes()
    report.write_bytes(promoted + b"\n")
    refused = runner.invoke(main, args)
    assert refused.exit_code == 1, refused.output
    if outcome == "cannot_judge":
        assert "is not the gate waiting for review" in refused.output
    else:
        assert "The review changed during approval checks" in refused.output
    report.write_bytes(promoted)

    approved = runner.invoke(main, args)
    assert approved.exit_code == 0, approved.output
    frozen = gate_output(runner)
    assert "Cross-review: frozen while the gate is approved" in frozen
    assert "Accepted by owner: factual-error 'about rain' (OK.)" in frozen


@pytest.mark.parametrize("legacy", [False, True], ids=["recorded_count", "legacy_state"])
def test_approval_preserves_review_history_but_reopens_with_a_fresh_budget(
    channel, tmp_path, review_pack, adapter, legacy
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output

    if legacy:
        # A v1 gate stored successful reviews only as a promoted file.
        state_file = video / "state.json"
        state = json.loads(state_file.read_text())
        revision = shown_revision(runner)
        state["gates"]["script-review"]["cross_review"].pop("reviews", None)
        state_file.write_text(json.dumps(state))
        assert shown_revision(runner) == revision
        assert "Review rounds: 0/4, reviews: 1/5, agent runs: 2/12" in gate_output(runner)

    for draft in range(2, 6):
        script.write_text(f"Draft {draft} about rain.\n")
        tick = runner.invoke(main, ["tick", "rain"])
        assert tick.exit_code == 0, tick.output
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    shown = gate_output(runner)
    assert "Cross-review: frozen while the gate is approved" in shown
    assert "Review rounds: 0/4, reviews: 5/5, agent runs: 6/12" in shown

    if legacy:
        state = json.loads(state_file.read_text())
        record = state["gates"]["script-review"]["cross_review"]
        del record["reviews"], record["approved_counts"]
        state_file.write_text(json.dumps(state))
        assert "script-review (write): approved" in gate_output(runner)

    (video / "brief.md").write_text("Make another scene about rain.\n")
    reopened = runner.invoke(main, ["tick", "rain"])
    assert reopened.exit_code == 0, reopened.output
    assert "Waiting for gate 'script-review'" in reopened.output
    if legacy:
        # The old harness could also have promoted a report after reopening.
        state = json.loads(state_file.read_text())
        del state["gates"]["script-review"]["cross_review"]["reviews"]
        state_file.write_text(json.dumps(state))
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 2/12" in gate_output(runner)
    if legacy:
        # Upgrade while the promoted review still matches the live draft.
        assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    script.write_text("Another draft about rain.\n")
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert "Review rounds: 0/4, reviews: 2/5, agent runs: 3/12" in gate_output(runner)


def reach_no_progress(tmp_path, adapter, drafts=None):
    adapter.drafts = drafts or ["A script about rain.\n"]
    adapter.review_for = lambda number, copies: {"defects": [defect()]}
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert cross_review(adapter.video.parent.parent).escalation == "no_progress"
    return runner


def test_status_and_gate_show_report_the_review_and_the_cap_it_reached(
    channel, tmp_path, review_pack, adapter
):
    adapter.drafts = [f"A script about rain, draft {number}.\n" for number in range(1, 9)]

    def review_for(number, copies):
        # The minor typo stays open; each blocker is fixed and a new one found.
        carried = [
            {**item, "status": "open" if item["code"] == "typo" else "resolved"}
            for item in previous_defects(copies)
        ]
        found = [defect(excerpt=f"draft {number}")]
        if number == 1:
            found.append(defect("typo", "script"))
        return {"defects": [*carried, *found]}

    adapter.review_for = review_for
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    status = status_output(runner)
    assert "Cross-review: waiting for the owner, the cap of 5 reviews was reached (round_cap)" in status
    assert "Review rounds: 4/4, reviews: 5/5, agent runs: 10/12" in status
    assert "Blocking defect: [blocker] factual-error at line 1: 'draft 5' - Fix factual-error." in status
    assert "Minor defect" not in status
    shown = gate_output(runner)
    assert "Revision: " in shown
    assert "Minor defect: [minor] typo at line 1: 'script' - Fix typo." in shown


def test_an_escalated_gate_is_approved_only_by_accepting_its_defects(channel, tmp_path, review_pack, adapter):
    runner = reach_no_progress(tmp_path, adapter)
    revision = shown_revision(runner)

    plain = runner.invoke(main, ["approve", "rain", "script-review", revision])
    assert plain.exit_code == 1
    assert "has open review issues: no_progress" in plain.output
    assert "--accept-defects" in plain.output
    unexplained = runner.invoke(main, ["approve", "rain", "script-review", revision, "--accept-defects"])
    assert unexplained.exit_code == 2
    assert "--accept-defects and --reason must be given together" in unexplained.output
    blank = runner.invoke(
        main, ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", " "]
    )
    assert blank.exit_code == 1

    accepted = runner.invoke(
        main,
        ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "The source says so."],
    )
    assert accepted.exit_code == 0, accepted.output
    record = cross_review(channel)
    assert (record.rounds, record.runs, record.escalation, record.triggered_by) == (0, 0, None, None)
    [acceptance] = record.acceptances
    assert acceptance.reason == "The source says so."
    assert acceptance.escalation == "no_progress"
    assert [key.as_list() for key in acceptance.defects] == [["factual-error", "about rain"]]
    gate = VideoState.load(channel / "videos/rain").gates["script-review"]
    # The accepted defects are part of the approved revision.
    assert gate.approved_revision == acceptance.revision != revision
    shown = gate_output(runner)
    assert "script-review (write): approved" in shown
    assert "Accepted by owner: factual-error 'about rain' (The source says so.)" in shown

    finished = runner.invoke(main, ["tick", "rain"])
    assert "is complete" in finished.output, finished.output


def test_an_accepted_defect_raised_again_on_a_later_revision_costs_no_round(
    channel, tmp_path, review_pack, adapter
):
    runner = reach_no_progress(
        tmp_path, adapter, ["A script about rain.\n", "A script about rain.\n", "So much rain, about rain.\n"]
    )
    accepted = runner.invoke(
        main,
        ["approve", "rain", "script-review", shown_revision(runner), "--accept-defects", "--reason", "Fine."],
    )
    assert accepted.exit_code == 0, accepted.output
    calls = len(adapter.calls)

    (review_pack / "write.md").write_text("Write a wetter script.\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls[calls:] == ["maker", "reviewer"]
    record = cross_review(channel)
    assert (record.rounds, record.escalation) == (0, None)
    shown = gate_output(runner)
    assert "Cross-review: clear" in shown
    assert "Blocking defect" not in shown
    assert "Accepted by owner: factual-error 'about rain' (Fine.)" in shown
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output


@pytest.mark.parametrize("escalation", ["reviewer_failed", "cannot_judge"])
def test_a_gate_without_a_usable_review_needs_accept_defects(
    channel, tmp_path, review_pack, adapter, escalation
):
    if escalation == "reviewer_failed":
        set_max_retries(channel, 0)
        adapter.mode = "exit"
    else:
        adapter.review_for = lambda number, copies: {
            "defects": [],
            "cannot_judge": [{"item": "sources", "reason": "No access."}],
        }
    runner = CliRunner()
    start_video(tmp_path, runner)
    runner.invoke(main, ["tick", "rain"])
    waiting = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'script-review'" in waiting.output, waiting.output
    shown = gate_output(runner)
    assert f"({escalation})" in shown
    if escalation == "cannot_judge":
        assert "Cannot judge: sources (required): No access." in shown
    revision = shown_revision(runner)

    plain = runner.invoke(main, ["approve", "rain", "script-review", revision])
    assert plain.exit_code == 1
    assert f"has open review issues: {escalation}" in plain.output
    accepted = runner.invoke(
        main,
        ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Checked by hand."],
    )
    assert accepted.exit_code == 0, accepted.output
    [acceptance] = cross_review(channel).acceptances
    assert (acceptance.escalation, acceptance.defects) == (escalation, [])
    assert f"Accepted by owner: {escalation} (Checked by hand.)" in gate_output(runner)
    finished = runner.invoke(main, ["tick", "rain"])
    assert "is complete" in finished.output, finished.output


def test_reviewer_failure_only_allows_approval_of_the_attempted_script(
    channel, tmp_path, review_pack, adapter
):
    set_max_retries(channel, 0)
    adapter.mode = "exit"
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    waiting = runner.invoke(main, ["tick", "rain"])
    assert waiting.exit_code == 0, waiting.output
    assert "Waiting for gate 'script-review'" in waiting.output

    revision_a = shown_revision(runner)
    approval = ["approve", "rain", "script-review"]
    waiver = ["--accept-defects", "--reason", "Checked by hand."]
    plain = runner.invoke(main, [*approval, revision_a])
    assert plain.exit_code == 1, plain.output
    assert "has open review issues: reviewer_failed" in plain.output

    script = channel / "videos/rain/artifacts/write/script.md"
    script_b = "A different script about sunshine.\n"
    script.write_text(script_b)
    shown = runner.invoke(main, ["gate", "show", "rain", "script-review", "--no-content"])
    assert shown.exit_code == 0, shown.output
    # Try any new revision the CLI offers; otherwise try the last offered one.
    offered = next(
        (
            line.removeprefix("Revision: ")
            for line in shown.output.splitlines()
            if line.startswith("Revision: ")
        ),
        None,
    )
    refused = runner.invoke(main, [*approval, offered or revision_a, *waiver])
    assert refused.exit_code == 1, refused.output
    assert "is not the gate waiting for review" in refused.output
    assert "script-review (write): upcoming" in shown.output
    assert "Cross-review: not reviewed yet" in shown.output
    assert offered is None

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    assert [review.copies["inputs/script/script.md"] for review in adapter.reviews] == [
        "A script about rain.\n",
        script_b,
    ]
    waiting = runner.invoke(main, ["tick", "rain"])
    assert waiting.exit_code == 0, waiting.output
    assert "Waiting for gate 'script-review'" in waiting.output
    revision_b = shown_revision(runner)
    assert revision_b != revision_a
    accepted = runner.invoke(main, [*approval, revision_b, *waiver])
    assert accepted.exit_code == 0, accepted.output


def test_new_reviewer_gets_a_fresh_attempt_after_a_legacy_checker_failed(
    channel, tmp_path, review_pack, adapter
):
    set_max_retries(channel, 0)
    writer = maker_stage()
    del writer["gate"], writer["review"]
    checker = {
        "id": "check-script",
        "executor": "command",
        "command": ["false"],
        "needs": ["script"],
        "produces": {"review": {"path": "review.json"}},
    }
    write_pack(channel, [writer, checker, finish_stage()])
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Stage 'check-script' failed — retries exhausted" in failed.output

    # Persist the checker's failure as an older kit did, without an attempt fingerprint.
    state_file = channel / "videos/rain/state.json"
    legacy_state = json.loads(state_file.read_text())
    del legacy_state["stages"]["check-script"]["attempt_fingerprint"]
    state_file.write_text(json.dumps(legacy_state))
    write_pack(channel, [maker_stage(), reviewer_stage(), finish_stage()])

    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert "Cross-review: clear" in gate_output(runner)
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output


def test_accept_defects_is_refused_for_a_clear_review(channel, tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    result = runner.invoke(
        main,
        ["approve", "rain", "script-review", shown_revision(runner), "--accept-defects", "--reason", "x"],
    )
    assert result.exit_code == 1
    assert "has no review issues to accept" in result.output


def test_a_running_stage_cannot_accept_defects(channel, tmp_path, monkeypatch, review_pack, adapter):
    runner = reach_no_progress(tmp_path, adapter)
    revision = shown_revision(runner)
    monkeypatch.setenv("REEL_IN_STAGE", "1")
    args = ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Looks fine."]
    result = runner.invoke(main, args)
    assert result.exit_code == 1
    assert "Cannot approve a gate from inside a Reel stage" in result.output
    rejected = runner.invoke(main, ["reject", "rain", "script-review", revision, "--note", "Redo."])
    assert rejected.exit_code == 1
    assert "Cannot reject a gate from inside a Reel stage" in rejected.output
    assert cross_review(channel).escalation == "no_progress"


@pytest.mark.parametrize("max_retries", [0, 1])
def test_exhausted_writer_repair_can_be_rejected_with_unchanged_inputs(
    channel, tmp_path, review_pack, adapter, max_retries
):
    set_max_retries(channel, max_retries)
    original = "A script about rain.\n"
    repaired = "A script about storms.\n"
    adapter.drafts = [original, "Failed repair.\n", repaired]

    def review_for(number, copies):
        if number == 1:
            adapter.maker_exit = 3
            return {"defects": [defect()]}
        return {"defects": []}

    adapter.review_for = review_for
    runner = CliRunner()
    start_video(tmp_path, runner)
    script = channel / "videos/rain/artifacts/write/script.md"

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Stage 'write' failed" in failed.output
    assert script.read_text() == original
    if max_retries:
        assert "retries exhausted" not in failed.output
        assert status_lines(runner)["script-review (write)"] == "upcoming"
        # A previously recorded repair failure can be exhausted on a later tick.
        set_max_retries(channel, 0)
        assert "Waiting for gate 'script-review'" in runner.invoke(main, ["tick", "rain"]).output
    else:
        assert "retries exhausted" in failed.output

    shown = gate_output(runner)
    for output in (status_output(runner), shown):
        assert "script-review (write): waiting" in output
        assert "(repair_failed)" in output
        assert "Blocking defect: [blocker] factual-error" in output
        assert "Last repair error: Agent 'codex' exited with status 3" in output
    assert original.rstrip() in shown
    assert "Review rounds: 1/4, reviews: 1/5, agent runs: 3/12" in shown

    waiting = runner.invoke(main, ["tick", "rain"])
    assert waiting.exit_code == 0, waiting.output
    assert "Waiting for gate 'script-review'" in waiting.output
    revision = shown_revision(runner)
    for options in ([], ["--accept-defects", "--reason", "Keep it."]):
        refused = runner.invoke(main, ["approve", "rain", "script-review", revision, *options])
        assert refused.exit_code == 1, refused.output
        assert "nothing to approve" in refused.output

    note = "Make the script about storms."
    script.write_text("An edit made after viewing the gate.\n")
    stale = runner.invoke(main, ["reject", "rain", "script-review", revision, "--note", note])
    assert stale.exit_code == 1, stale.output
    assert "does not match the requested revision" in stale.output
    script.write_text(original)

    rejected = runner.invoke(main, ["reject", "rain", "script-review", revision, "--note", note])
    assert rejected.exit_code == 0, rejected.output
    assert script.read_text() == original
    assert "Review rounds: 0/4, reviews: 0/5, agent runs: 0/12" in status_output(runner)

    adapter.maker_exit = 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert note in adapter.maker_prompts[-1]
    assert note in adapter.reviews[-1].prompt
    assert script.read_text() == repaired
    assert "Cross-review: clear" in gate_output(runner)
    new_revision = shown_revision(runner)
    assert new_revision != revision
    approved = runner.invoke(main, ["approve", "rain", "script-review", new_revision])
    assert approved.exit_code == 0, approved.output


@pytest.mark.parametrize("retry_limit", [1, 2])
def test_failed_repair_stays_reject_only_after_a_rubric_change_at_the_run_cap(
    channel, tmp_path, monkeypatch, review_pack, adapter, retry_limit
):
    shrink_run_cap(monkeypatch, 4)
    set_max_retries(channel, 0)

    def block_first_draft(number, copies):
        adapter.maker_exit = 3
        return {"defects": [defect()]}

    adapter.review_for = block_first_draft
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "retries exhausted" in runner.invoke(main, ["tick", "rain"]).output
    revision = shown_revision(runner)

    state_file = channel / "videos/rain/state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))
    # Retry without feeding the writer a defect code the new rubric no longer knows.
    (review_pack / "severities.yaml").write_text("severities:\n  typo: minor\n")
    set_max_retries(channel, retry_limit)
    adapter.maker_exit = 4
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Agent 'codex' exited with status 4" in failed.output
    assert "Reviewer's blocking defects" not in adapter.maker_prompts[-1]
    assert "(repair_failed)" in gate_output(runner)

    for limit in (retry_limit, retry_limit + 1):
        set_max_retries(channel, limit)
        waiting = runner.invoke(main, ["tick", "rain"])
        assert waiting.exit_code == 0, waiting.output
        assert "Waiting for gate 'script-review'" in waiting.output
        assert shown_revision(runner) == revision
        for output in (status_output(runner), gate_output(runner)):
            assert "(repair_failed)" in output
            assert "Blocking defect: [blocker] factual-error" in output
            assert "Last repair error: Agent 'codex' exited with status 4" in output
            assert "reviews: 1/5, agent runs: 4/4" in output
        refused = runner.invoke(
            main, ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "OK"]
        )
        assert refused.exit_code == 1, refused.output
        assert "nothing to approve" in refused.output
    assert adapter.calls == ["maker", "reviewer", "maker", "maker"]


@pytest.mark.parametrize("damage", ["review", "draft", "missing"])
def test_lost_proof_cancels_a_stopped_repair_even_with_an_obsolete_rubric(
    channel, tmp_path, review_pack, adapter, damage
):
    set_max_retries(channel, 0)

    def fail_repair(number, copies):
        adapter.maker_exit = 3
        return {"defects": [defect()]}

    adapter.review_for = fail_repair
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "retries exhausted" in runner.invoke(main, ["tick", "rain"]).output
    assert "(repair_failed)" in gate_output(runner)

    artifacts = channel / "videos/rain/artifacts"
    script = artifacts / "write/script.md"
    if damage == "review":
        (artifacts / "check-script/review.json").write_text('{"defects": []}')
    elif damage == "draft":
        script.write_text("A different script about rain.\n")
    else:
        script.unlink()
    (review_pack / "severities.yaml").write_text("severities:\n  typo: minor\n")
    stopped = runner.invoke(main, ["tick", "rain"])
    assert stopped.exit_code == 1, stopped.output
    assert "Stage 'write' retries exhausted" in stopped.output
    assert "repair_failed" not in status_output(runner)
    assert not cross_review(channel).round_pending

    set_max_retries(channel, 1)
    adapter.maker_exit = 0
    adapter.review_for = clear_review
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Reviewer's blocking defects" not in adapter.maker_prompts[-1]
    assert "previous_defects" not in adapter.reviews[-1].context
    assert "Cross-review: clear" in gate_output(runner)


@pytest.mark.parametrize("changed", ["brief", "prompt", "retry limit"])
def test_exhausted_writer_repair_can_resume_without_rejection(
    channel, tmp_path, review_pack, adapter, changed
):
    set_max_retries(channel, 0)
    repaired = "A script about storms.\n"
    adapter.drafts = ["A script about rain.\n", "Failed repair.\n", repaired]

    def review_for(number, copies):
        if number == 1:
            adapter.maker_exit = 3
            return {"defects": [defect()]}
        return {"defects": [defect(status="resolved")]}

    adapter.review_for = review_for
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Stage 'write' failed — retries exhausted" in failed.output
    assert "(repair_failed)" in gate_output(runner)

    if changed == "brief":
        (video / "brief.md").write_text("Make a scene about storms.\n")
    elif changed == "prompt":
        (review_pack / "write.md").write_text("Write a shorter script.\n")
    else:
        set_max_retries(channel, 1)

    adapter.maker_exit = 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert (video / "artifacts/write/script.md").read_text() == repaired
    assert "Cross-review: clear" in gate_output(runner)


def test_reject_resets_the_loop_and_its_note_outranks_the_rubric(channel, tmp_path, review_pack, adapter):
    adapter.drafts = ["A script about rain.\n", "A script about rain.\n", "A script about storms.\n"]
    adapter.review_for = lambda number, copies: {"defects": [defect()]} if number == 1 else {"defects": []}
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert cross_review(channel).escalation == "no_progress"

    note = "Make it about storms."
    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", note]
    )
    assert rejected.exit_code == 0, rejected.output
    record = cross_review(channel)
    assert (record.rounds, record.runs, record.triggered_by, record.escalation) == (0, 0, None, None)

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert adapter.calls == ["maker", "reviewer", "maker", "maker", "reviewer"]
    assert note in adapter.maker_prompts[-1]
    review_prompt = adapter.reviews[-1].prompt
    assert f"the owner's note wins.\nOwner's rejection note:\n{note}" in review_prompt
    assert "Owner's rejection note" not in adapter.reviews[0].prompt
    record = cross_review(channel)
    assert (record.rounds, record.runs, record.escalation) == (0, 2, None)


def test_an_approved_gate_freezes_its_review(channel, tmp_path, review_pack, adapter):
    adapter.review_for = lambda number, copies: {"defects": [defect("typo", "script")]}
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output

    (review_pack / "rubric.md").write_text("Judge harder.\n")
    stages = [maker_stage(), reviewer_stage(), finish_stage()]
    stages[1]["model"] = "stricter-reviewer"
    write_pack(channel, stages)
    lines = status_lines(runner)
    assert lines["check-script"] == "complete — Frozen while gate 'script-review' is approved."
    assert lines["script-review (write)"] == "approved"
    assert "Minor defect: [minor] typo" in gate_output(runner)

    finished = runner.invoke(main, ["tick", "rain"])
    assert "is complete" in finished.output, finished.output
    assert adapter.calls == ["maker", "reviewer"]
    assert status_lines(runner)["script-review (write)"] == "approved"

    # Changing the reviewed artifact still changes the revision.
    (channel / "videos/rain/artifacts/write/script.md").write_text("Edited by hand.\n")
    assert status_lines(runner)["script-review (write)"] != "approved"


def approve_reviewer_failure(channel, tmp_path, adapter):
    set_max_retries(channel, 0)
    adapter.mode = "exit"
    runner = CliRunner()
    start_video(tmp_path, runner)
    runner.invoke(main, ["tick", "rain"])
    waiting = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'script-review'" in waiting.output, waiting.output
    args = [
        "approve",
        "rain",
        "script-review",
        shown_revision(runner),
        "--accept-defects",
        "--reason",
        "By hand.",
    ]
    accepted = runner.invoke(main, args)
    assert accepted.exit_code == 0, accepted.output
    return runner


def test_an_approved_gate_without_a_promoted_review_reports_it_as_not_reviewed(
    channel, tmp_path, review_pack, adapter
):
    runner = approve_reviewer_failure(channel, tmp_path, adapter)

    status = status_output(runner)
    assert "blocked" not in status
    assert status_lines(runner)["check-script"].startswith("failed")
    assert "script-review (write): approved" in status
    shown = gate_output(runner)
    assert "Cross-review: not reviewed yet" in shown
    assert "cannot read the review" not in shown


def test_a_tick_after_accepting_a_reviewer_failure_keeps_the_approval(
    channel, tmp_path, review_pack, adapter
):
    runner = approve_reviewer_failure(channel, tmp_path, adapter)

    finished = runner.invoke(main, ["tick", "rain"])
    assert "is complete" in finished.output, finished.output
    assert adapter.calls == ["maker", "reviewer"]
    assert cross_review(channel).escalation is None
    assert status_lines(runner)["script-review (write)"] == "approved"


@pytest.mark.parametrize(
    "severities",
    [
        "severities:\n  factual-error: blocker\n",
        "severities:\n  factual-error: blocker\n  typo: major\n",
    ],
)
def test_rubric_edits_after_approval_leave_the_frozen_review_readable(
    channel, tmp_path, review_pack, adapter, severities
):
    adapter.review_for = lambda number, copies: {
        "defects": [defect("typo", "script", severity="minor")],
        "cannot_judge": [{"item": "sources", "reason": "The cited material was unavailable."}],
    }
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    shown = gate_output(runner)
    assert "Cannot judge: sources (required): The cited material was unavailable." in shown
    revision = shown_revision(runner)
    approved = runner.invoke(
        main, ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Checked."]
    )
    assert approved.exit_code == 0, approved.output

    (review_pack / "severities.yaml").write_text(severities)
    status = status_output(runner)
    assert "blocked" not in status
    assert status_lines(runner)["check-script"].startswith("complete")
    assert "script-review (write): approved" in status
    shown = gate_output(runner)
    assert "Cross-review: frozen while the gate is approved" in shown
    assert "[minor] typo at line 1: 'script'" in shown
    assert "Cannot judge: sources: The cited material was unavailable." in shown
    assert "cannot read the review" not in shown


def test_a_review_after_a_clear_verdict_starts_afresh(channel, tmp_path, review_pack, adapter):
    adapter.drafts = [
        "A script about rain.\n",
        "A script about storms.\n",
        "A script about storms, retold.\n",
        "A script about storms, retold well.\n",
    ]
    reviews = {
        1: {"defects": [defect()]},
        2: {"defects": [defect(status="resolved")]},
        3: {"defects": [defect("weak-hook", "retold")]},
        4: {"defects": [defect("weak-hook", "retold", status="resolved")]},
    }
    adapter.review_for = lambda number, copies: reviews[number]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert cross_review(channel).triggered_by is None

    # A new brief reruns the maker for a reason other than a review.
    (channel / "videos/rain/brief.md").write_text("Make a scene about storms.\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert "previous_defects" not in adapter.reviews[2].context
    assert "previous_defects" in adapter.reviews[3].context
    assert adapter.calls == ["maker", "reviewer"] * 4
    assert cross_review(channel).rounds == 2


def test_a_maker_rerun_unrelated_to_a_review_does_not_continue_the_last_round(
    channel, tmp_path, review_pack, adapter
):
    runner = reach_no_progress(
        tmp_path, adapter, ["A script about rain.\n", "A script about rain.\n", "More about rain.\n"]
    )
    assert cross_review(channel).triggered_by is not None

    (channel / "videos/rain/brief.md").write_text("Make a longer scene about rain.\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    # A fresh review of the new script: its blocker sends the maker back once more.
    assert "previous_defects" not in adapter.reviews[1].context
    assert adapter.calls == ["maker", "reviewer", "maker", "maker", "reviewer", "maker"]
    record = cross_review(channel)
    assert (record.rounds, record.escalation) == (2, "no_progress")
    assert "Reviewer's blocking defects" not in adapter.maker_prompts[2]


def test_an_unreadable_previous_review_after_a_rubric_change_is_reviewed_afresh(
    channel, tmp_path, monkeypatch, review_pack, adapter
):
    adapter.drafts = ["A script about rain.\n", "A script about storms.\n"]
    adapter.review_for = lambda number, copies: {"defects": [defect()]} if number == 1 else {"defects": []}
    runner = CliRunner()
    start_video(tmp_path, runner)
    save = VideoState.save

    def interrupt(state, path):
        save(state, path)
        record = state.gates["script-review"].cross_review if "script-review" in state.gates else None
        if record is not None and record.rounds == 1 and state.stages["write"].status == "pending":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt)
        assert runner.invoke(main, ["tick", "rain"]).exit_code == 1

    # The rubric drops the code the last review used, so that review no longer parses.
    (review_pack / "severities.yaml").write_text("severities:\n  typo: minor\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert "is reviewed afresh" in result.output
    assert "Reviewer's blocking defects" not in adapter.maker_prompts[1]
    assert "previous_defects" not in adapter.reviews[1].context
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]


def test_a_review_file_changed_after_promotion_is_reviewed_again(channel, tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    revision = shown_revision(runner)

    # Someone edits the promoted review; its verdict no longer matches the revision.
    review_file = channel / "videos/rain/artifacts/check-script/review.json"
    review_file.write_text(json.dumps({"defects": [defect()]}))
    lines = status_lines(runner)
    assert lines["check-script"] == "stale — The review file changed after it was promoted."
    assert lines["script-review (write)"] == "upcoming"
    refused = runner.invoke(main, ["approve", "rain", "script-review", revision])
    assert refused.exit_code == 1

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker", "reviewer", "reviewer"]
    assert json.loads(review_file.read_text())["defects"] == []


def test_the_run_cap_stops_a_maker_that_never_succeeded(channel, tmp_path, review_pack, adapter):
    set_max_retries(channel, 15)
    adapter.maker_exit = 5
    runner = CliRunner()
    start_video(tmp_path, runner)

    for _ in range(20):
        result = runner.invoke(main, ["tick", "rain"])
        if result.exit_code == 0:
            break
        assert "Stage 'write' failed" in result.output
    assert adapter.calls == ["maker"] * 12
    assert "Waiting for gate 'script-review'" in result.output
    assert cross_review(channel).escalation == "run_cap"
    shown = gate_output(runner)
    assert "script-review (write): waiting" in shown
    assert "nothing to approve" in shown
    revision = shown_revision(runner)
    refused = runner.invoke(
        main, ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Ship it."]
    )
    assert refused.exit_code == 1
    assert "nothing to approve" in refused.output

    rejected = runner.invoke(main, ["reject", "rain", "script-review", revision, "--note", "Try a haiku."])
    assert rejected.exit_code == 0, rejected.output
    adapter.maker_exit = 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert adapter.calls == ["maker"] * 13 + ["reviewer"]
    assert "Try a haiku." in adapter.maker_prompts[-1]


def test_reject_gives_a_failed_reviewer_new_attempts(channel, tmp_path, review_pack, adapter):
    set_max_retries(channel, 0)
    adapter.mode = "exit"
    runner = CliRunner()
    start_video(tmp_path, runner)
    runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate" in runner.invoke(main, ["tick", "rain"]).output
    assert cross_review(channel).escalation == "reviewer_failed"

    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", "Again."]
    )
    assert rejected.exit_code == 0, rejected.output
    progress = VideoState.load(channel / "videos/rain").stages["check-script"]
    assert (progress.status, progress.failures, progress.error) == ("pending", 0, None)

    adapter.mode = "pass"
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    # The maker writes the same script again; the reviewer still gets a new attempt.
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]
    assert cross_review(channel).escalation is None
    assert "Cross-review: clear" in gate_output(runner)


def test_legacy_retry_after_rejecting_a_gate_without_a_report(channel, tmp_path, review_pack, adapter):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    adapter.mode = "exit"
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 1
    assert "Waiting for gate" in runner.invoke(main, ["tick", "rain"]).output
    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", "Try again."]
    )
    assert rejected.exit_code == 0, rejected.output
    adapter.mode = "pass"
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    (review_pack / "rubric.md").write_text("Check the sources.\n")
    adapter.mode = "exit"
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 1

    state_file = adapter.video / "state.json"
    state = json.loads(state_file.read_text())
    del state["gates"]["script-review"]["cross_review"]["reviews"]
    state_file.write_text(json.dumps(state))
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 3/12" in gate_output(runner)
    (review_pack / "rubric.md").write_text("Check the sources and quotations.\n")
    adapter.mode = "pass"
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert "Review rounds: 0/4, reviews: 2/5, agent runs: 4/12" in gate_output(runner)


def test_an_approved_review_keeps_the_severities_it_was_judged_with(channel, tmp_path, review_pack, adapter):
    adapter.review_for = lambda number, copies: {"defects": [defect("typo", "script")]}
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    review_file = channel / "videos/rain/artifacts/check-script/review.json"
    # The harness records the severity it computed when the review was promoted.
    assert json.loads(review_file.read_text())["defects"][0]["severity"] == "minor"
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output

    (review_pack / "severities.yaml").write_text(
        "severities:\n  factual-error: blocker\n  weak-hook: major\n  typo: major\n"
    )
    shown = gate_output(runner)
    assert "Minor defect: [minor] typo at line 1: 'script'" in shown
    assert "Blocking defect" not in shown


@pytest.fixture
def budget_codex(tmp_path, monkeypatch):
    calls = tmp_path / "dispatched"
    calls.touch()
    executable = tmp_path / "codex"
    open_defect = defect()
    executable.write_text(
        f"""#!{sys.executable}
import json
import os
import signal
import sys
from pathlib import Path

calls = Path({str(calls)!r})
count = len(calls.read_text().splitlines())
assert os.environ["REEL_IN_STAGE"] == "1"
if sys.argv[-2:] == ["login", "status"]:
    if os.environ.get("TEST_CODEX_WAIT_FOR_OBSERVER"):
        from time import monotonic, sleep
        deadline = monotonic() + 3
        while True:
            ready = [
                entry for entry in calls.parent.glob("executed-*")
                if (calls.parent / entry.name.replace("executed-", "kill-requested-")).exists()
            ]
            if len(ready) > count:
                break
            if monotonic() >= deadline:
                sys.exit(1)
            sleep(0.01)
    if os.environ.get("TEST_CODEX_SIGNED_OUT_AT") == str(count):
        if marker := os.environ.get("TEST_CODEX_LOGIN_DENIED"):
            Path(marker).touch()
        sys.exit(1)
    print("Logged in using ChatGPT")
    sys.exit(0)

sys.stdin.read()
model = next(arg.removeprefix("--model=") for arg in sys.argv if arg.startswith("--model="))
with calls.open("a") as log:
    print(model, file=log)
if os.environ.get("TEST_CODEX_INTERRUPT"):
    (calls.parent / "maker-pid").write_text(str(os.getpid()))
    os.kill(os.getppid(), signal.SIGINT)
    signal.pause()
if model == "maker":
    Path("script.md").write_text("A script about rain.\\n" if not count else "A script about storms.\\n")
else:
    defects = []
    if os.environ.get("TEST_CODEX_REPAIR"):
        defect = {open_defect!r}
        defects = [defect if count == 1 else dict(defect, status="resolved")]
    Path("review.json").write_text(json.dumps({{"defects": defects}}))
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    return calls


@pytest.mark.parametrize(
    ("signed_out_at", "stage"),
    [
        pytest.param(0, "write", id="writer"),
        pytest.param(1, "check-script", id="reviewer"),
        pytest.param(2, "write", id="repair-writer"),
        pytest.param(3, "check-script", id="repair-reviewer"),
    ],
)
def test_signed_out_agent_does_not_spend_cross_review_runs(
    tmp_path, channel, monkeypatch, review_pack, budget_codex, signed_out_at, stage
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    repair = signed_out_at >= 2
    if repair:
        monkeypatch.setenv("TEST_CODEX_REPAIR", "1")
    with monkeypatch.context() as signed_out:
        signed_out.setenv("TEST_CODEX_SIGNED_OUT_AT", str(signed_out_at))
        denied = [runner.invoke(main, ["tick", "rain"]) for _ in range(13)]

    dispatched_while_signed_out = budget_codex.read_text().splitlines()
    resumed = runner.invoke(main, ["tick", "rain"])
    shown = gate_output(runner)
    assert "Cross-review: clear" in shown, shown
    assert f"reviews: {2 if repair else 1}/5, agent runs: {4 if repair else 2}/12" in shown
    for attempt in denied:
        assert attempt.exit_code == 1, attempt.output
        assert f"Stage {stage!r} failed: Codex requires a ChatGPT login" in attempt.output
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    expected = ["maker", "reviewer"] * (2 if repair else 1)
    assert dispatched_while_signed_out == expected[:signed_out_at]
    assert budget_codex.read_text().splitlines() == expected


@pytest.mark.parametrize("persistent", [False, True], ids=["transient", "persistent"])
def test_state_write_failure_after_agent_login_denial(
    channel, tmp_path, monkeypatch, review_pack, budget_codex, persistent
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    login_denied = tmp_path / "login-denied"
    state_path = channel / "videos/rain/state.json"
    write_atomically = video_module.write_atomically

    def fail_after_login_denial(path, contents, *, staging=None):
        if path == state_path and login_denied.exists():
            if not persistent:
                login_denied.unlink()
            raise OSError("Cannot write video state")
        write_atomically(path, contents, staging=staging)

    with monkeypatch.context() as fault:
        fault.setenv("TEST_CODEX_SIGNED_OUT_AT", "0")
        fault.setenv("TEST_CODEX_LOGIN_DENIED", str(login_denied))
        fault.setattr(video_module, "write_atomically", fail_after_login_denial)
        denied = runner.invoke(main, ["tick", "rain"])

    assert denied.exit_code == 1, denied.output
    assert budget_codex.read_text() == ""
    if persistent:
        assert "Error: Cannot write video state" in denied.output
        return

    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, (denied.output, resumed.output)
    assert "Stage 'write' failed: Codex requires a ChatGPT login" in denied.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 2/12" in gate_output(runner)


def assert_retained_dispatch(channel, diagnostic, stage, cause, runs):
    assert cause in diagnostic, diagnostic
    assert "could not confirm" in diagnostic
    staging = channel / "videos/rain/.staging"
    assert (staging / "pending-command").is_file()
    [scratch] = staging.glob(f"{stage}-*.agent")
    assert (scratch / "work").is_dir()
    assert cross_review(channel).runs == runs
    assert not (channel / "videos/rain/artifacts" / stage).exists()
    return scratch


def reap_stopped_fixture(pid):
    # The test may own a zombie after an inconclusive cleanup. Reap only
    # fixture children so the next tick can observe a missing process group.
    wait_for_exit(pid)
    try:
        assert os.waitpid(pid, os.WNOHANG)[0] == pid
    except ChildProcessError:
        assert process_is_gone(pid)


def test_dispatched_agent_interrupt_spends_a_cross_review_run(
    channel, tmp_path, monkeypatch, review_pack, budget_codex, private_fd_table_available
):
    runner = CliRunner()
    start_video(tmp_path, runner)

    with monkeypatch.context() as interrupted_agent:
        interrupted_agent.setenv("TEST_CODEX_INTERRUPT", "1")
        interrupted = runner.invoke(main, ["tick", "rain"])
    assert interrupted.exit_code == 1, interrupted.output
    assert budget_codex.read_text().splitlines() == ["maker"]
    if sys.platform == "linux" and not private_fd_table_available:
        assert_retained_dispatch(channel, interrupted.output, "write", "was interrupted", 1)
        reap_stopped_fixture(int((tmp_path / "maker-pid").read_text()))
    else:
        assert "Aborted!" in interrupted.output

    # Click can report the interrupt before Codex closes its inherited video lock.
    deadline = monotonic() + 5
    with (channel / "videos/rain/.staging/tick.lock").open() as lock:
        while True:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    pytest.fail("Interrupted Codex did not release the video lock within 5 seconds.")
                sleep(0.05)

    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 3/12" in gate_output(runner)


FAKE_CODEX = """#!/bin/sh
case "$*" in
  *"login status"*) echo "Logged in using ChatGPT"; exit 0 ;;
esac
cat > /dev/null
case "$*" in
  *--model=maker*) echo "A script about rain." > script.md; exit 0 ;;
esac
echo "reviewing slowly"
"$FAKE_CODEX_PYTHON" -c '
import os
from pathlib import Path
from time import monotonic, sleep

stop = Path(os.environ["FAKE_CODEX_STOP"])
deadline = monotonic() + 30
while not stop.exists() and monotonic() < deadline:
    sleep(0.01)
stop.with_suffix(".survived").touch()
' &
echo $$ $! > "$FAKE_CODEX_PIDS"
wait
"""


def run_reviewer_timeout(channel):
    # The PID file is evidence for assertions only. The private owner adopts
    # descendants before dispatch and stops survivors even without that file.
    stop = channel / "stop-reviewer"
    stop.unlink(missing_ok=True)
    command = tick_command("""
import json
import os
from ctypes import CDLL
from pathlib import Path
from time import monotonic, sleep
from click.testing import CliRunner
from reel import agents

agents.AGENT_TIMEOUT_SECONDS = 1
os.environ["FAKE_CODEX_PYTHON"] = sys.executable
stop = Path("stop-reviewer").absolute()
os.environ["FAKE_CODEX_STOP"] = str(stop)
if sys.platform == "linux" and CDLL(None).prctl(36, 1, 0, 0, 0):
    raise RuntimeError("Cannot adopt reviewer children")
reaped = []
try:
    result = CliRunner().invoke(main, sys.argv[1:])
    print(json.dumps([result.exit_code, result.output]), flush=True)
finally:
    stop.touch()
    if sys.platform == "linux":
        # __WNOTHREAD keeps optional observer children with their launchers.
        deadline = monotonic() + 5
        while monotonic() < deadline:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG | 0x20000000)
            except ChildProcessError:
                break
            if pid:
                reaped.append(pid)
            else:
                sleep(0.01)
        else:
            raise RuntimeError("reviewer fixture cleanup exceeded five seconds")
    if stop.with_suffix(".survived").exists():
        raise RuntimeError("reviewer helper survived until fixture cleanup")
print(json.dumps(reaped))
""")
    # Files keep diagnostics readable even if a descendant holds an output FD.
    with TemporaryFile("w+") as stdout, TemporaryFile("w+") as stderr:
        owner = subprocess.Popen(command, cwd=channel, stdout=stdout, stderr=stderr, shell=False)
        watchdog = None
        cleanup = ""
        try:
            owner.wait(timeout=20)
        except subprocess.TimeoutExpired as error:
            watchdog = error
        finally:
            # Let the live owner collect its children and flush the CLI result.
            stop.touch()
            if owner.poll() is None:
                try:
                    owner.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    owner.kill()
                    try:
                        owner.wait(timeout=5)
                    except subprocess.TimeoutExpired as error:
                        cleanup = f" Final wait after kill timed out after {error.timeout} seconds."
        stdout.seek(0)
        stderr.seek(0)
        reply = stdout.read()
        if watchdog is not None:
            raise pytest.fail.Exception(
                f"Reviewer owner timed out after {watchdog.timeout} seconds.{cleanup}\n"
                f"{reply}\n{stderr.read()}"
            ) from watchdog
        assert owner.returncode == 0, f"{reply}\n{stderr.read()}"
    outcome, children = reply.splitlines()
    exit_code, output = json.loads(outcome)
    return exit_code, output, json.loads(children)


@pytest.mark.parametrize("max_retries", [1, 0])
def test_a_timed_out_agent_run_is_killed_and_counts_as_a_failure(
    channel, tmp_path, monkeypatch, review_pack, max_retries, private_fd_table_available
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codex = bin_dir / "codex"
    codex.write_text(FAKE_CODEX)
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    reviewer_pids = tmp_path / "pids"
    monkeypatch.setenv("FAKE_CODEX_PIDS", str(reviewer_pids))
    set_max_retries(channel, max_retries)
    runner = CliRunner()
    start_video(tmp_path, runner)

    started = monotonic()
    exit_code, output, reaped = run_reviewer_timeout(channel)
    assert monotonic() - started < 20
    assert exit_code == 1, output
    leader, child = map(int, reviewer_pids.read_text().split())
    if sys.platform == "linux" and not private_fd_table_available:
        assert_retained_dispatch(channel, output, "check-script", "timed out after 1 seconds", 2)
    else:
        assert "Stage 'check-script' failed" in output
        assert "timed out after 1 seconds" in output
        assert "reviewing slowly" in output
        assert leader not in reaped
    assert process_is_gone(leader)
    assert process_is_gone(child)
    assert not (channel / "stop-reviewer.survived").exists(), output
    progress = VideoState.load(channel / "videos/rain").stages["check-script"]
    assert (progress.status, progress.failures) == ("failed", 1)

    if max_retries == 0:
        exit_code, waiting, _ = run_reviewer_timeout(channel)
        assert exit_code == 0, waiting
        assert "Waiting for gate 'script-review'" in waiting, waiting
        assert cross_review(channel).escalation == "reviewer_failed"


def process_is_gone(pid):
    # A killed process can stay a zombie briefly until it is reaped.
    deadline = monotonic() + 5
    while monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        sleep(0.05)
    return False


def tick_command(entrypoint="main()"):
    source = Path(__file__).resolve().parents[1] / "src"
    return [
        sys.executable,
        "-I",
        "-c",
        f"import sys; sys.path.insert(0, sys.argv.pop(1)); from reel.cli import main; {entrypoint}",
        str(source),
        "tick",
        "rain",
    ]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin worker startup")
def test_interrupt_before_login_publication_is_not_a_cleanup_failure(
    tmp_path, channel, review_pack, monkeypatch
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    fake = tmp_path / "codex"
    fake.write_text('#!/bin/sh\n: > "$CALLED"\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("CALLED", str(tmp_path / "called"))
    monkeypatch.setenv("PATH", str(tmp_path))
    # Pause the isolated worker before it has read the command or spawned a target.
    fault = """
signal.signal(signal.SIGINT, signal.SIG_DFL)
os.kill(os.getppid(), signal.SIGINT)
import time
time.sleep(3)
"""
    worker = stage_environment._SUPERVISOR_WORKER.replace("mode, _, *args", fault + "mode, _, *args")
    monkeypatch.setattr(stage_environment, "_SUPERVISOR_WORKER", worker)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert "Aborted!" in result.output
    assert not (tmp_path / "called").exists()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
    assert not list((channel / "videos/rain/.staging").glob("*.agent"))


@pytest.mark.parametrize("dispatched_agent", ["login"], indirect=True)
def test_killed_tick_during_agent_login_recovers_scratch(dispatched_agent, tmp_path, adapter):
    tick, leader, child, work, runner, _ = dispatched_agent
    tick.kill()
    assert tick.wait(timeout=5) == -signal.SIGKILL
    # The Darwin supervisor survives tick and pins the exited leader until
    # its helper stops. Reparenting, not PID disappearance, proves exit.
    stop_login_leader(tmp_path)
    busy = runner.invoke(main, ["tick", "rain"])
    assert busy.exit_code == 1, busy.output
    assert "agent process group" in busy.output
    assert work.is_dir()
    assert not adapter.calls
    (tmp_path / "stop-child").touch()
    wait_for_exit(child)
    wait_for_exit(leader)
    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    assert not work.parent.exists()
    assert adapter.calls == ["maker", "reviewer"]


@pytest.mark.usefixtures("private_fd_table")
@pytest.mark.skipif(sys.platform != "linux", reason="Linux post-kill procfs observer")
@pytest.mark.parametrize("dispatched_agent", ["blocked-cleanup"], indirect=True)
def test_blocked_post_kill_observation_retains_agent_scratch(dispatched_agent, tmp_path, adapter):
    tick, _, _, work, runner, _ = dispatched_agent
    tick.send_signal(signal.SIGTERM)
    assert tick.wait(timeout=4) == 1
    assert (tmp_path / "probe-started").exists()
    assert "cleanup deadline" in (tmp_path / "tick.stderr").read_text()
    assert (work / "script.md").read_text() == "partial\n"
    assert (work.parents[1] / "pending-command").is_file()
    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    assert not work.parent.exists()


@pytest.mark.usefixtures("private_fd_table")
@pytest.mark.skipif(sys.platform != "linux", reason="Linux observer stalls")
@pytest.mark.parametrize("phase", ["before-exec", "after-exec", "late-registration"])
def test_stalled_login_observer_does_not_hold_video_lock(
    channel, tmp_path, review_pack, budget_codex, monkeypatch, reap_orphans, phase
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    release = tmp_path / "release-observers"
    if phase == "after-exec":
        monkeypatch.setenv("TEST_CODEX_WAIT_FOR_OBSERVER", "1")
    delayed_exit = """\
import os, sys, time
from pathlib import Path
directory = Path(sys.argv[1])
(directory / f"executed-{os.getpid()}").touch()
for _ in range(1500):
    if (directory / "release-observers").exists():
        break
    time.sleep(0.01)
"""
    setup = f"""
from pathlib import Path
import subprocess
import time
from fcntl import LOCK_SH, flock
directory = Path({str(tmp_path)!r})
phase = {phase!r}
launch = subprocess.Popen
def intercept(args, **kwargs):
    if stage_environment._GENERATION_WORKER not in args:
        return launch(args, **kwargs)
    # Register the fork before it can stall on either side of exec. The
    # shared lock spans fork, even if the launcher disappears before return.
    with (directory / "registration").open("a") as registry:
        flock(registry, LOCK_SH)
        if (directory / "closed").exists():
            raise OSError("registration closed")
        def before_exec():
            if phase == "late-registration":
                for _ in range(1500):
                    if (directory / "seal-contended").exists():
                        break
                    time.sleep(0.01)
                else:
                    os._exit(1)
            (directory / f"owned-{{os.getpid()}}").touch()
            os.close(registry.fileno())
            if phase != "after-exec":
                for _ in range(1500):
                    if (directory / "release-observers").exists():
                        break
                    time.sleep(0.01)
                os._exit(1)
        kwargs["preexec_fn"] = before_exec
        if phase == "after-exec":
            args = [sys.executable, "-I", "-S", "-c", {delayed_exit!r}, str(directory)]
        child = launch(args, **kwargs)
        if phase == "after-exec":
            # Model delayed kernel exit after SIGKILL without blocking a real process.
            child.kill = lambda: (directory / f"kill-requested-{{child.pid}}").touch()
        return child
subprocess.Popen = intercept
"""
    # Intercept only login observers, not the subsequent maker/reviewer.
    anchor = "request = marshal.load(stream)"
    worker = stage_environment._SUPERVISOR_WORKER.replace(
        anchor, anchor + f"\n        if request[-1]: exec({setup!r})"
    )
    monkeypatch.setattr(stage_environment, "_SUPERVISOR_WORKER", worker)
    monkeypatch.setattr(agents, "LOGIN_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(stage_environment, "COMMAND_CLEANUP_SECONDS", 1)
    try:
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 0, result.output
        assert budget_codex.read_text().splitlines() == ["maker", "reviewer"]
        if phase == "after-exec":
            executed = list(tmp_path.glob("executed-*"))
            assert len(executed) == 2
            for entry in executed:
                pid = int(entry.name.removeprefix("executed-"))
                assert (tmp_path / f"kill-requested-{pid}").exists()
                assert os.waitpid(pid, os.WNOHANG) == (0, 0)
        elif phase == "late-registration":
            assert not list(tmp_path.glob("owned-*"))
        with (channel / "videos/rain/.staging/tick.lock").open("a") as lock:
            flock(lock, LOCK_EX | LOCK_NB)
    finally:
        release.touch()
        reaped = reap_registered_processes(tmp_path, monotonic() + 5)
    registered = {int(path.name.removeprefix("owned-")) for path in tmp_path.glob("owned-*")}
    assert registered
    if phase == "late-registration":
        assert (tmp_path / "seal-contended").exists()
        assert reaped == registered


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID namespace setup")
@pytest.mark.parametrize("phase", ["login", "agent"])
def test_namespace_lookup_denial_refunds_only_before_dispatch(
    channel, tmp_path, review_pack, budget_codex, monkeypatch, phase
):
    runner = CliRunner()
    set_max_retries(channel, 0)
    start_video(tmp_path, runner)
    fault = f"""
def deny_namespace():
    raise PermissionError("namespace lookup denied")
if request[-1] == {phase == "login"!r}:
    stage_environment.command_pid_namespace = deny_namespace
"""
    anchor = "request = marshal.load(stream)"
    worker = stage_environment._SUPERVISOR_WORKER.replace(anchor, anchor + f"\n        exec({fault!r})")
    with monkeypatch.context() as denied:
        denied.setattr(stage_environment, "_SUPERVISOR_WORKER", worker)
        result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1, result.output
    assert "namespace lookup denied" in result.output, result.output
    assert "could not confirm" not in result.output
    assert not budget_codex.read_text()
    video = channel / "videos/rain"
    assert VideoState.load(video).stages["write"].failures == 0
    assert cross_review(channel).runs == 0
    assert not (video / ".staging/pending-command").exists()
    assert not list((video / ".staging").glob("*.agent"))
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert budget_codex.read_text().splitlines() == ["maker", "reviewer"]
    assert cross_review(channel).runs == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Linux login subreaper")
def test_denied_login_subreaper_refunds_before_dispatch(
    channel, tmp_path, review_pack, budget_codex, monkeypatch
):
    runner = CliRunner()
    set_max_retries(channel, 0)
    start_video(tmp_path, runner)
    anchor = "from ctypes import CDLL, get_errno\n"
    denial = """
            from types import SimpleNamespace
            CDLL = lambda *args, **kwargs: SimpleNamespace(prctl=lambda *args: -1)
            get_errno = lambda: 1
"""
    with monkeypatch.context() as patch:
        worker = stage_environment._SUPERVISOR_WORKER.replace(anchor, anchor + denial)
        patch.setattr(stage_environment, "_SUPERVISOR_WORKER", worker)
        result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert "Cannot adopt login descendants" in result.output, result.output
    assert not budget_codex.read_text()
    assert VideoState.load(channel / "videos/rain").stages["write"].failures == 0
    assert cross_review(channel).runs == 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert cross_review(channel).runs == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Linux login subreaper")
@pytest.mark.parametrize(
    ("dispatched_agent", "interrupt"),
    [("separate-group", False), ("separate-group-interrupt", True)],
    indirect=["dispatched_agent"],
)
def test_login_cancellation_retains_scratch_for_other_group(dispatched_agent, tmp_path, adapter, interrupt):
    tick, leader, helper, work, runner, alive = dispatched_agent
    assert os.getpgid(helper) == helper
    assert os.getsid(helper) == leader
    if interrupt:
        tick.send_signal(signal.SIGINT)
    assert tick.wait(timeout=10) == 1
    diagnostic = (tmp_path / "tick.stderr").read_text()
    assert ("was interrupted" if interrupt else "timed out after 3 seconds") in diagnostic, diagnostic
    with pytest.raises(BlockingIOError):
        flock(alive, LOCK_EX | LOCK_NB)
    assert (work / "script.md").read_text() == "partial\n"
    assert (work.parents[1] / "pending-command").exists()
    busy = runner.invoke(main, ["tick", "rain"])
    assert busy.exit_code == 1, busy.output
    assert "already running" in busy.output
    supervisor = int(Path(f"/proc/{helper}/stat").read_text().rpartition(") ")[2].split()[1])
    assert f"login supervisor {supervisor}" in busy.output
    assert "PPID" in busy.output
    assert "retry" in busy.output
    assert "stop it" not in busy.output
    assert not adapter.calls
    assert work.is_dir()
    (tmp_path / "stop-child").touch()
    wait_for_exit(helper)
    wait_for_supervisor_unlock(work)
    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    assert not work.parent.exists()


def wait_for_supervisor_unlock(work):
    deadline = monotonic() + 5
    with (work.parents[1] / "tick.lock").open("a") as lock:
        while True:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                assert monotonic() < deadline, "supervisor still holds the lock"
                sleep(0.01)


@pytest.mark.parametrize("dispatched_agent", ["login-timeout"], indirect=True)
def test_login_timeout_stops_helper_before_removing_scratch(
    dispatched_agent, tmp_path, private_fd_table_available
):
    tick, leader, _, work, _, alive = dispatched_agent
    assert tick.wait(timeout=12) == 1
    flock(alive, LOCK_EX | LOCK_NB)
    if sys.platform == "linux" and not private_fd_table_available:
        assert_unconfirmed_login(tmp_path, work, "timed out after 5 seconds")
        return
    with pytest.raises(ProcessLookupError):
        os.kill(leader, 0)
    assert not work.parent.exists()


def assert_unconfirmed_login(tmp_path, work, cause):
    diagnostic = (tmp_path / "tick.stderr").read_text()
    assert cause in diagnostic, diagnostic
    assert "could not confirm" in diagnostic
    assert (work.parents[1] / "pending-command").is_file()
    assert (work / "script.md").read_text() == "partial\n"
    assert not (tmp_path / "agent-started").exists()


def stop_login_leader(tmp_path):
    (tmp_path / "stop-leader").touch()
    deadline = monotonic() + 4
    while not (tmp_path / "orphaned").exists():
        assert monotonic() < deadline, "login helper was not reparented"
        sleep(0.01)


@pytest.mark.parametrize(
    ("dispatched_agent", "finish"),
    [
        ("login-timeout", "drain"),
        ("login-timeout", "timeout"),
        ("login-interrupt", signal.SIGINT),
        ("login-interrupt", signal.SIGTERM),
        ("login-interrupt", signal.SIGHUP),
    ],
    indirect=["dispatched_agent"],
)
def test_login_leader_exits_before_helper(
    channel, tmp_path, dispatched_agent, finish, private_fd_table_available
):
    tick, leader, child, work, _, alive = dispatched_agent
    stop_login_leader(tmp_path)
    # Wait for the supervisor to observe exit. It must not abandon the helper
    # or release the leader's process-group identity while login is pending.
    with pytest.raises(subprocess.TimeoutExpired):
        tick.wait(timeout=0.25)
    os.kill(leader, 0)
    assert work.is_dir()
    assert not (tmp_path / "agent-started").exists()
    if finish == "drain":
        (tmp_path / "stop-child").touch()
        assert tick.wait(timeout=10) == 0
        assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "finished"
    else:
        if finish != "timeout":
            tick.send_signal(finish)
        assert tick.wait(timeout=12) != 0
        if sys.platform == "linux" and not private_fd_table_available:
            cause = "timed out after 5 seconds" if finish == "timeout" else "was interrupted"
            assert_unconfirmed_login(tmp_path, work, cause)
            flock(alive, LOCK_EX | LOCK_NB)
            wait_for_exit(child)
            return
        diagnostic = (tmp_path / "tick.stderr").read_text()
        if finish == "timeout":
            assert "Timed out checking Codex login" in diagnostic
        else:
            assert "Aborted!" in diagnostic
        assert not (tmp_path / "agent-started").exists()
    flock(alive, LOCK_EX | LOCK_NB)
    with pytest.raises(ProcessLookupError):
        os.kill(leader, 0)
    assert not work.parent.exists()
    wait_for_exit(child)


def wait_for_exit(pid):
    if sys.platform == "linux":
        deadline = monotonic() + 5
        while True:
            try:
                if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
                    return
            except ChildProcessError:
                # A private login reaper can still own (or have reaped) this helper.
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
            assert monotonic() < deadline
            sleep(0.01)
    else:
        assert process_is_gone(pid)


@pytest.fixture
def reap_orphans():
    # Make the test worker the adoptive parent even under a non-reaping PID 1.
    if sys.platform != "linux":
        yield
        return
    libc = CDLL(None)
    previous = c_int()
    get_subreaper, set_subreaper = 37, 36
    assert libc.prctl(get_subreaper, byref(previous), 0, 0, 0) == 0
    assert libc.prctl(set_subreaper, 1, 0, 0, 0) == 0
    try:
        yield
    finally:
        assert libc.prctl(set_subreaper, previous.value, 0, 0, 0) == 0


def stop_fixture_processes(tick, tmp_path):
    # A helper can outlive tick without ever publishing the dispatch marker.
    # Request cooperative exit, never send a signal using recorded numbers.
    deadline = monotonic() + 8
    (tmp_path / "stop-leader").touch()
    (tmp_path / "stop-child").touch()
    if tick.poll() is None:
        tick.terminate()
        try:
            tick.wait(timeout=max(0, deadline - monotonic() - 2))
        except subprocess.TimeoutExpired:
            tick.kill()
            tick.wait(timeout=max(0, deadline - monotonic()))
    reap_registered_processes(tmp_path, deadline)


def reap_registered_processes(tmp_path, deadline):
    # A child inherits its parent's shared registration lock across exec.
    # Seal the roster only after every outstanding registrar has closed it.
    (tmp_path / "closing").touch()
    with (tmp_path / "registration").open("a") as registry:
        while True:
            try:
                flock(registry, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                (tmp_path / "seal-contended").touch()
                assert monotonic() < deadline, "fixture registration did not close"
                sleep(0.01)
        (tmp_path / "closed").touch()
        pending = [int(path.name.removeprefix("owned-")) for path in tmp_path.glob("owned-*")]
    reaped = set()
    while pending:
        remaining = []
        for pid in pending:
            if sys.platform == "linux":
                try:
                    if os.waitpid(pid, os.WNOHANG)[0] == pid:
                        reaped.add(pid)
                        continue
                except ChildProcessError:
                    pass
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            remaining.append(pid)
        pending = remaining
        if pending:
            assert monotonic() < deadline, f"fixture processes still present: {pending}"
            sleep(0.01)
    return reaped


@contextmanager
def running_agent(channel, tmp_path, monkeypatch, mode):
    runner = CliRunner()
    start_video(tmp_path, runner)
    marker = tmp_path / "dispatched"
    codex = tmp_path / "codex"
    codex.write_text(f"""#!{sys.executable}
import os
import signal
import subprocess
import sys
from fcntl import LOCK_EX, LOCK_SH, flock
from pathlib import Path
from time import sleep

marker = Path(os.environ["MARKER"])
if sys.argv[1] == "child":
    registry = os.fdopen(int(sys.argv[2]), "a")
    if "LATE_REGISTRATION" in os.environ:
        (marker.parent / "before-ready").touch()
        for _ in range(1000):
            if (marker.parent / "closing").exists():
                break
            sleep(0.01)
else:
    registry = (marker.parent / "registration").open("a")
    flock(registry, LOCK_SH)
if (marker.parent / "closed").exists():
    sys.exit(1)
(marker.parent / f"owned-{{os.getpid()}}").touch()
(marker.parent / f"owned-{{os.getpgrp()}}").touch()
login = sys.argv[-2:] == ["login", "status"]
if login and sys.platform == "linux":
    (marker.parent / f"owned-{{os.getppid()}}").touch()
if login and ("STALL_LOGIN" not in os.environ or marker.exists()):
    print("Logged in using ChatGPT")
    sys.exit(0)
if marker.exists():
    (marker.parent / "agent-started").touch()
    if "--model=maker" in sys.argv:
        Path("script.md").write_text("finished")
    else:
        Path("review.json").write_text('{{"defects":[]}}')
    sys.exit(0)
if sys.argv[1] == "child":
    registry.close()
    if "LATE_REGISTRATION" in os.environ:
        (marker.parent / "registered-late").write_text(str(os.getpid()))
        sys.exit(0)
    # No inherited video lock: recovery must also check the group.
    with (Path.cwd() / "alive").open("w") as alive:
        flock(alive, LOCK_EX)
        if "PAUSE_BEFORE_READY" in os.environ:
            (marker.parent / "before-ready").touch()
            while not (marker.parent / "stop-child").exists():
                sleep(0.01)
            sys.exit(0)
        draft = marker.with_suffix(".tmp")
        leader = os.getppid()
        draft.write_text(f"{{os.getsid(0)}} {{os.getpid()}} {{Path.cwd()}}")
        draft.replace(marker)
        for _ in range(3000):
            if leader and os.getppid() != leader:
                (marker.parent / "orphaned").touch()
                leader = None
            if (marker.parent / "stop-child").exists():
                break
            sleep(0.01)
    sys.exit(0)
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_IGN)
sys.stdin.read()
Path("script.md").write_text("partial\\n")
child = subprocess.Popen(
    [sys.executable, __file__, "child", str(registry.fileno())],
    pass_fds=(registry.fileno(),), shell=False,
    process_group=0 if "SEPARATE_GROUP" in os.environ else None,
)
if "LATE_REGISTRATION" not in os.environ:
    (marker.parent / f"owned-{{child.pid}}").touch()
registry.close()
for _ in range(3000):
    if (marker.parent / "stop-leader").exists() or child.poll() is not None:
        break
    sleep(0.01)
if login:
    print("Logged in using ChatGPT")
""")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("MARKER", str(marker))
    launch = tick_command()
    if sys.platform == "linux":
        # Register each isolated supervisor before it can launch a target.
        registration = (
            "import os\nfrom pathlib import Path\n"
            f"Path({str(tmp_path)!r}, f'owned-{{os.getpid()}}').touch()\n"
        )
        launch[3] = launch[3].replace(
            "main()",
            "from reel import stage_environment as stages; "
            f"stages._SUPERVISOR_WORKER = {registration!r} + stages._SUPERVISOR_WORKER; main()",
        )
    if mode == "before-ready":
        monkeypatch.setenv("PAUSE_BEFORE_READY", "1")
    if mode == "late-registration":
        monkeypatch.setenv("LATE_REGISTRATION", "1")
    if mode in ("agent-separate-group", "agent-separate-timeout"):
        monkeypatch.setenv("SEPARATE_GROUP", "1")
        timeout = 3 if mode == "agent-separate-timeout" else 60
        launch[3] = launch[3].replace(
            "main()",
            "from reel import agents, stage_environment as stages; "
            f"agents.AGENT_TIMEOUT_SECONDS = {timeout}; "
            "stages.COMMAND_CLEANUP_SECONDS = 1; main()",
        )
    if mode == "lost-supervisor" and sys.platform == "linux":
        # Exercise passive recovery even when the supervisor dies with tick.
        fault = "from ctypes import CDLL\nassert CDLL(None).prctl(1, 9, 0, 0, 0) == 0\n"
        launch[3] = launch[3].replace(
            "main()", f"stages._SUPERVISOR_WORKER = {fault!r} + stages._SUPERVISOR_WORKER; main()"
        )
    if mode in ("separate-group", "separate-group-interrupt"):
        monkeypatch.setenv("SEPARATE_GROUP", "1")
        monkeypatch.setenv("STALL_LOGIN", "1")
        # SIGINT must settle inside tick.wait(10), well before the login timeout.
        timeout = 60 if mode == "separate-group-interrupt" else 3
        launch[3] = launch[3].replace(
            "main()",
            f"from reel import agents, stage_environment; agents.LOGIN_TIMEOUT_SECONDS = {timeout}; "
            "stage_environment.COMMAND_CLEANUP_SECONDS = 1; main()",
        )
    if mode == "blocked-cleanup":
        fault = f"""
import time
from pathlib import Path
def stall(*args):
    Path({str(tmp_path / "probe-started")!r}).touch()
    time.sleep(10)
"""
        setup = f"""
from reel import stage_environment as stages
{fault}
stages.COMMAND_CLEANUP_SECONDS = 0.8
anchor = "from reel import stage_environment\\n"
stages._GENERATION_WORKER = stages._GENERATION_WORKER.replace(
    anchor, anchor + {fault!r} + "if sys.argv[5] == 'killed': stall()\\n"
)
stages._SUPERVISOR_WORKER = stages._SUPERVISOR_WORKER.replace(
    anchor, anchor + "stage_environment._GENERATION_WORKER = " + repr(stages._GENERATION_WORKER) + "\\n"
)
main()
"""
        launch[3] = launch[3].replace("main()", setup)
    if mode in ("login", "login-timeout", "login-interrupt"):
        monkeypatch.setenv("STALL_LOGIN", "1")
        if mode != "login":
            # A lost signal cannot pass by hitting the natural timeout within 12s.
            timeout = 60 if mode == "login-interrupt" else 5
            launch[3] = launch[3].replace(
                "main()", f"from reel import agents; agents.LOGIN_TIMEOUT_SECONDS = {timeout}; main()"
            )
    if mode is True:
        launch = ["/bin/sh", "-c", "trap '' INT; exec \"$@\"", "--", *launch]
    with (tmp_path / "tick.stderr").open("w") as errors:
        tick = subprocess.Popen(launch, cwd=channel, stderr=errors, start_new_session=True, shell=False)
    try:
        yield tick, runner, marker
    finally:
        stop_fixture_processes(tick, tmp_path)


@pytest.mark.parametrize("mode", ["before-ready", "late-registration"])
def test_agent_fixture_stops_before_readiness(
    channel, tmp_path, monkeypatch, review_pack, reap_orphans, mode
):
    with running_agent(channel, tmp_path, monkeypatch, mode) as (tick, _, marker):
        deadline = monotonic() + 10
        while not (tmp_path / "before-ready").exists():
            assert tick.poll() is None
            assert monotonic() < deadline
            sleep(0.01)
        assert not marker.exists()
        if mode == "late-registration":
            tick.kill()
            tick.wait(timeout=5)
    if mode == "late-registration":
        late_pid = (tmp_path / "registered-late").read_text()
        assert (tmp_path / f"owned-{late_pid}").exists()
    for path in tmp_path.glob("owned-*"):
        with pytest.raises(ProcessLookupError):
            os.kill(int(path.name.removeprefix("owned-")), 0)


@pytest.fixture
def dispatched_agent(channel, tmp_path, monkeypatch, review_pack, reap_orphans, request):
    mode = getattr(request, "param", False)
    with running_agent(channel, tmp_path, monkeypatch, mode) as (tick, runner, marker):
        deadline = monotonic() + 10
        while not marker.exists():
            assert tick.poll() is None, (tmp_path / "tick.stderr").read_text()
            assert monotonic() < deadline, "agent did not dispatch"
            sleep(0.01)
        leader, child, work = marker.read_text().strip().split(" ", 2)
        with (Path(work) / "alive").open() as alive:
            with pytest.raises(BlockingIOError):
                flock(alive, LOCK_EX | LOCK_NB)
            yield tick, int(leader), int(child), Path(work), runner, alive


@pytest.mark.parametrize("dispatched_agent", [False, True], indirect=True, ids=["default", "ignored"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_interrupted_agent_stops_before_tick_exits(
    channel, tmp_path, monkeypatch, dispatched_agent, signum, private_fd_table_available
):
    tick, leader, child, work, runner, alive = dispatched_agent
    tick.send_signal(signum)
    assert tick.wait(timeout=8) != 0
    flock(alive, LOCK_EX | LOCK_NB)
    if sys.platform == "linux" and not private_fd_table_available:
        diagnostic = (tmp_path / "tick.stderr").read_text()
        scratch = assert_retained_dispatch(channel, diagnostic, "write", "was interrupted", 1)
        assert scratch == work.parent
        assert (work / "script.md").read_text() == "partial\n"
        reap_stopped_fixture(leader)
    else:
        # No grace period after confirmed cleanup: the leader must be reaped.
        with pytest.raises(ProcessLookupError):
            os.kill(leader, 0)
    # The isolated supervisor now collects the agent's orphaned child.
    assert process_is_gone(child)
    assert not (channel / "videos/rain/artifacts/write/script.md").exists()
    shrink_run_cap(monkeypatch, 1)
    result = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'script-review'" in result.output, result.output
    assert cross_review(channel).escalation == "run_cap"
    assert not work.parent.exists()


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="Agent session ownership")
@pytest.mark.parametrize(
    ("dispatched_agent", "signum"),
    [
        ("agent-separate-group", signal.SIGTERM),
        ("agent-separate-group", signal.SIGKILL),
        ("agent-separate-timeout", None),
    ],
    indirect=["dispatched_agent"],
)
def test_interrupted_agent_retains_scratch_for_other_group(
    channel, tmp_path, dispatched_agent, signum, adapter
):
    tick, leader, helper, work, runner, alive = dispatched_agent
    assert os.getpgid(helper) == helper
    assert os.getsid(helper) == leader
    if signum is not None:
        tick.send_signal(signum)
    assert tick.wait(timeout=6) != 0
    if signum == signal.SIGKILL:
        (tmp_path / "stop-leader").touch()
    else:
        diagnostic = (tmp_path / "tick.stderr").read_text()
        cause = "was interrupted" if signum else "timed out after 3 seconds"
        assert cause in diagnostic, diagnostic
        assert "cleanup deadline" in diagnostic
    wait_for_exit(leader)
    with pytest.raises(BlockingIOError):
        flock(alive, LOCK_EX | LOCK_NB)
    assert (work / "script.md").read_text() == "partial\n"
    journal = work.parents[1] / "pending-command"
    record = journal.read_bytes()
    if sys.platform == "linux":
        with (journal.parent / "tick.lock").open("a") as lock, pytest.raises(BlockingIOError):
            flock(lock, LOCK_EX | LOCK_NB)
    else:
        # No inherited lock or original group: recovery must check the session.
        wait_for_supervisor_unlock(work)
        with pytest.raises(ProcessLookupError):
            os.killpg(leader, 0)
    busy = runner.invoke(main, ["tick", "rain"])
    assert busy.exit_code == 1, busy.output
    assert "already running" in busy.output
    assert journal.read_bytes() == record
    assert not adapter.calls
    assert not (channel / "videos/rain/artifacts/write/script.md").exists()
    assert cross_review(channel).runs == 1
    (tmp_path / "stop-child").touch()
    wait_for_exit(helper)
    wait_for_supervisor_unlock(work)
    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    assert not work.parent.exists()
    assert not journal.exists()
    assert cross_review(channel).runs == 3


@pytest.mark.skipif(sys.platform != "linux", reason="Linux session recovery")
@pytest.mark.parametrize("signal_record", [b"", b"killed\n"], ids=["lost", "signalled"])
def test_missing_agent_group_requires_session_evidence(
    tmp_path, channel, review_pack, adapter, monkeypatch, signal_record
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"

    # Interrupt at the adapter boundary after the gate charge is persisted.
    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(adapter, "run", interrupt)
        assert "Aborted!" in runner.invoke(main, ["tick", "rain"]).output
    assert cross_review(channel).runs == 1
    staging = video / ".staging"
    scratch = staging / "write-previous.agent"
    scratch.mkdir()
    partial = scratch / "partial"
    partial.touch()
    namespace = stage_environment.command_pid_namespace()
    session = 12345
    journal = staging / "pending-command"
    record = f"{session} {namespace} {scratch.name}\n".encode() + signal_record
    journal.write_bytes(record)

    def missing_group(pgid, signum):
        assert (pgid, signum) == (session, 0)
        raise ProcessLookupError

    # Simulate only the process table, not the result of the session scan.
    # The helper is in a different group (23456) in the original session.
    table = tmp_path / "processes"
    table.mkdir()
    helper = table / "23456"
    helper.mkdir()
    (helper / "stat").write_text(f"23456 (helper) S 1 23456 {session} " + "0 " * 13 + "1\n")

    def session_evidence(pgid, observed_namespace, query):
        assert (pgid, observed_namespace) == (session, namespace)
        assert query == "session"
        counters = iter(range(6)) if changing else iter([7, 7])

        def verified_open(name, flags, parent):
            if name == "stat":
                (table / name).write_text(f"processes {next(counters)}\n")
            return os.open(name, flags, dir_fd=parent)

        with monkeypatch.context() as view:
            view.setattr(os, "getsid", lambda pid: session if pid == 23456 else None)
            root = os.open(table, os.O_RDONLY | os.O_DIRECTORY)
            try:
                drained = stage_environment._linux_drained(
                    pgid,
                    root,
                    verified_open,
                    lambda name, fd: (helper / name).read_bytes(),
                    group_killed=False,
                )
            finally:
                os.close(root)
        return b"drained" if drained else None

    monkeypatch.setattr(os, "killpg", missing_group)
    monkeypatch.setattr(stage_environment, "killpg", missing_group)
    monkeypatch.setattr(stage_environment, "_linux_evidence", session_evidence)
    for changing in (False, True):
        if changing:
            helper.rename(table / "exited")
        busy = runner.invoke(main, ["tick", "rain"])
        assert busy.exit_code == 1, busy.output
        assert "already running" in busy.output
        assert journal.read_bytes() == record
        assert partial.exists()
        assert not adapter.calls
        assert cross_review(channel).runs == 1
    changing = False
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert not journal.exists()
    assert not scratch.exists()
    assert adapter.calls == ["maker", "reviewer"]
    assert cross_review(channel).runs == 3
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert adapter.calls == ["maker", "reviewer"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID namespaces")
@pytest.mark.parametrize("drained", [False, True])
def test_agent_namespace_change_retains_scratch_and_guides_retry(
    channel, tmp_path, review_pack, adapter, monkeypatch, drained
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    staging = channel / "videos/rain/.staging"
    scratch = staging / f"write-{'a' * 32}.agent"
    scratch.mkdir(parents=True)
    partial = scratch / "partial"
    partial.touch()
    journal = staging / "pending-command"
    record = f"{'drained' if drained else os.getpid()} 1:1 {scratch.name}\n".encode()
    journal.write_bytes(record)
    with monkeypatch.context() as changed:
        changed.setattr(video_module, "command_pid_namespace", lambda: "2:2")
        changed.setattr(
            video_module, "command_group_is_drained", lambda *a, **kw: pytest.fail("wrong namespace")
        )
        busy = runner.invoke(main, ["tick", "rain"])
    assert busy.exit_code == 1, busy.output
    assert "different PID namespace" in busy.output
    assert "previous agent may still be running" in busy.output
    assert "original" in busy.output
    assert "retry" in busy.output
    assert scratch.name in busy.output
    assert journal.name in busy.output
    assert journal.read_bytes() == record
    assert partial.exists()
    assert not adapter.calls
    if drained:
        monkeypatch.setattr(video_module, "command_pid_namespace", lambda: "1:1")
        recovered = runner.invoke(main, ["tick", "rain"])
        assert recovered.exit_code == 0, recovered.output
        assert not scratch.exists()
        assert not journal.exists()
        assert adapter.calls == ["maker", "reviewer"]


@pytest.mark.parametrize("dispatched_agent", ["lost-supervisor"], indirect=True)
def test_killed_tick_recovers_only_after_agent_stops(
    channel, tmp_path, dispatched_agent, adapter, monkeypatch, private_fd_table_available
):
    tick, leader, child, work, runner, _ = dispatched_agent
    script = channel / "videos/rain/artifacts/write/script.md"
    active = runner.invoke(main, ["tick", "rain"])
    assert active.exit_code == 1
    assert "already running" in active.output
    assert (work / "script.md").read_text() == "partial\n"

    tick.kill()
    assert tick.wait(timeout=5) == -signal.SIGKILL
    busy = runner.invoke(main, ["tick", "rain"])
    assert busy.exit_code == 1
    assert "agent" in busy.output, busy.output
    assert "stop" in busy.output
    assert "retry" in busy.output
    assert str(leader) in busy.output
    assert (work / "script.md").read_text() == "partial\n"
    assert not script.exists()
    assert not adapter.calls

    (tmp_path / "stop-leader").touch()
    wait_for_exit(leader)
    still_busy = runner.invoke(main, ["tick", "rain"])
    assert still_busy.exit_code == 1, still_busy.output
    assert "agent process group" in still_busy.output
    assert (work / "script.md").read_text() == "partial\n"
    (tmp_path / "stop-child").touch()
    # Leave both Linux zombies in their original group throughout recovery.
    wait_for_exit(child)
    if sys.platform == "linux" and private_fd_table_available:
        for fault in ("missing", "overmounted", "blocked"):
            with monkeypatch.context() as patch:
                setup = f"""
import os
import time
original_open = os.open
def altered_open(path, flags, *args, **kwargs):
    if path == "stat" and kwargs.get("dir_fd") is not None and os.readlink(
        f"/proc/self/fd/{{kwargs['dir_fd']}}"
    ) == "/proc":
        if {fault!r} == "missing":
            raise FileNotFoundError("no global counters")
        if {fault!r} == "blocked":
            time.sleep(15)
        return original_open({str(tmp_path / "counter")!r}, flags)
    return original_open(path, flags, *args, **kwargs)
os.open = altered_open
"""
                (tmp_path / "counter").write_text("processes 1\n")
                anchor = "from reel import stage_environment\n"
                worker = stage_environment._GENERATION_WORKER.replace(anchor, anchor + setup)
                patch.setattr(stage_environment, "_GENERATION_WORKER", worker)
                started = monotonic()
                uncertain = runner.invoke(main, ["tick", "rain"])
                assert monotonic() - started < 5
                assert uncertain.exit_code == 1, uncertain.output
                assert "reap" in uncertain.output
                assert "retry" in uncertain.output
                assert work.is_dir()
                assert not adapter.calls
        # Only the test's two known zombies remain. Keep the counter stable
        # regardless of unrelated forks in other workers on the same host.
        setup = """
import io
import os
original_fdopen = os.fdopen
def stable_counter(fd, *args, **kwargs):
    if os.readlink(f"/proc/self/fd/{fd}") == "/proc/stat":
        os.close(fd)
        return io.BytesIO(b"processes 1\\n")
    return original_fdopen(fd, *args, **kwargs)
os.fdopen = stable_counter
"""
        worker = stage_environment._GENERATION_WORKER.replace(anchor, anchor + setup)
        monkeypatch.setattr(stage_environment, "_GENERATION_WORKER", worker)
    elif sys.platform == "linux":
        # Reaping the original group alone cannot exclude sibling groups.
        for pid in (leader, child):
            assert os.waitpid(pid, os.WNOHANG)[0] == pid
        uncertain = runner.invoke(main, ["tick", "rain"])
        assert uncertain.exit_code == 1
        assert "already running" in uncertain.output
        assert work.is_dir()
        assert not adapter.calls
        assert cross_review(channel).runs == 1
        return
    recovered = runner.invoke(main, ["tick", "rain"])
    assert recovered.exit_code == 0, recovered.output
    assert not work.parent.exists()
    assert script.read_text() == "A script about rain.\n"
    assert cross_review(channel).runs == 3


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin agent session observations")
@pytest.mark.parametrize("uncertain", ["unreadable", "new-member", "reused-pid"])
def test_darwin_agent_recovery_requires_a_stable_session_snapshot(
    channel, tmp_path, review_pack, adapter, monkeypatch, uncertain
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    staging = channel / "videos/rain/.staging"
    scratch = staging / "write-previous.agent"
    scratch.mkdir(parents=True)
    journal = staging / "pending-command"
    record = f"12345 - {scratch.name}\n"
    journal.write_text(record)
    # Simulate an absent group and incomplete observations in the probe
    # process. No historical PID is passed to a real process operation.
    fault = f"""
import itertools
probe = os.getpid()
member = probe + 1
def missing(*args):
    raise ProcessLookupError
os.killpg = missing
os.getsid = lambda pid: probe
stage_environment._darwin_is_zombie = lambda pid: False
snapshots = itertools.cycle(([probe], [probe, member]))
identities = itertools.count(10)
def members(group):
    if {uncertain!r} == "new-member":
        return next(snapshots)
    return [probe, member]
def identity(pid):
    if pid == probe:
        return 1
    return next(identities) if {uncertain!r} == "reused-pid" else None
stage_environment._darwin_group_members = members
stage_environment._darwin_unique_id = identity
"""
    anchor = "mode, _, *args = sys.argv[2:]"
    with monkeypatch.context() as patch:
        worker = stage_environment._SUPERVISOR_WORKER.replace(anchor, fault + anchor)
        patch.setattr(stage_environment, "_SUPERVISOR_WORKER", worker)
        busy = runner.invoke(main, ["tick", "rain"])
    assert busy.exit_code == 1, busy.output
    assert "already running" in busy.output
    assert journal.read_text() == record
    assert scratch.is_dir()
    assert not adapter.calls


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process unique ID")
@pytest.mark.parametrize("new_session", [True, False])
def test_reused_agent_group_does_not_block_or_signal_an_unrelated_session(
    tmp_path, dispatched_agent, adapter, new_session
):
    tick, leader, child, work, runner, _ = dispatched_agent
    tick.kill()
    tick.wait(timeout=5)
    (tmp_path / "stop-leader").touch()
    wait_for_exit(leader)
    (tmp_path / "stop-child").touch()
    wait_for_exit(child)
    journal = work.parents[1] / "pending-command"
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=new_session,
        process_group=None if new_session else 0,
        shell=False,
    )
    try:
        # Model numeric reuse without waiting for the kernel PID counter to wrap.
        pid, record = journal.read_bytes().split(b" ", 1)
        assert int(pid) == leader
        journal.write_bytes(str(other.pid).encode() + b" " + record)
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 0, result.output
        assert other.poll() is None
        assert not work.parent.exists()
    finally:
        other.kill()
        other.wait(timeout=5)


def shrink_run_cap(monkeypatch, runs):
    monkeypatch.setattr(cross_review_module, "MAX_RUNS", runs)
    monkeypatch.setattr(video_module, "MAX_RUNS", runs)


TAMPER_REVIEW = """video="$(dirname "$(dirname "$(dirname "$(dirname "$REEL_ARTIFACT")")")")"
printf '{"defects": []}' > "$video/artifacts/check-script/review.json"
"""


def test_accepting_defects_refuses_a_review_changed_during_approval_checks(
    channel, tmp_path, monkeypatch, review_pack, adapter
):
    shrink_run_cap(monkeypatch, 3)
    adapter.review_for = lambda number, copies: {"defects": [defect()]}
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'script-review'" in result.output, result.output
    assert cross_review(channel).escalation == "run_cap"
    revision = shown_revision(runner)

    # A blocking check that first runs at approval rewrites the review it was judged by.
    (review_pack / "tamper.sh").write_text(TAMPER_REVIEW)
    declare_check(review_pack, "pack.yaml", "tamper", "script", ["sh", "tamper.sh"], uses=["tamper.sh"])
    args = ["approve", "rain", "script-review", revision, "--accept-defects", "--reason", "Fine."]
    refused = runner.invoke(main, args)
    assert refused.exit_code == 1, refused.output
    assert "The review changed during approval checks" in refused.output
    gate = VideoState.load(channel / "videos/rain").gates["script-review"]
    assert gate.approved_revision is None
    assert gate.cross_review.acceptances == []


def test_a_stale_maker_past_the_run_cap_can_be_rejected(channel, tmp_path, monkeypatch, review_pack, adapter):
    shrink_run_cap(monkeypatch, 2)
    adapter.review_for = lambda number, copies: {"defects": [defect()]} if number == 1 else {"defects": []}
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'script-review'" in runner.invoke(main, ["tick", "rain"]).output
    assert cross_review(channel).escalation == "run_cap"

    (review_pack / "write.md").write_text("Write a different script.\n")
    ticked = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'script-review'" in ticked.output, ticked.output
    shown = gate_output(runner)
    assert "script-review (write): waiting" in shown
    assert "nothing to approve" in shown
    assert adapter.calls == ["maker", "reviewer"]

    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", "Shorter."]
    )
    assert rejected.exit_code == 0, rejected.output
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]
    assert "Shorter." in adapter.maker_prompts[-1]
    assert "Cross-review: clear" in gate_output(runner)


def test_reject_reviews_identical_output_again_with_the_owner_note(channel, tmp_path, review_pack, adapter):
    adapter.review_for = lambda number, copies: {"defects": [defect()]} if number == 1 else {"defects": []}
    runner = reach_no_progress(tmp_path, adapter)
    adapter.review_for = lambda number, copies: {"defects": []}
    assert adapter.calls == ["maker", "reviewer", "maker"]

    note = "The rain detail is intended."
    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", note]
    )
    assert rejected.exit_code == 0, rejected.output
    assert status_lines(runner)["script-review (write)"] == "upcoming"

    # The maker writes the same script; the reviewer still runs again and gets the note.
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker", "reviewer", "maker", "maker", "reviewer"]
    assert f"Owner's rejection note:\n{note}" in adapter.reviews[-1].prompt
    assert "Cross-review: clear" in gate_output(runner)


def test_switch_reuses_current_review_and_does_not_reactivate_approved_feedback(
    channel, tmp_path, review_pack, adapter
):
    runner = CliRunner()
    start_video(tmp_path, runner)

    def invoke(*args):
        result = runner.invoke(main, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    gate = "script-review"
    note = "Keep the rain detail."
    invoke("tick", "rain")
    invoke("reject", "rain", gate, shown_revision(runner), "--note", note)
    invoke("tick", "rain")
    assert note in adapter.reviews[-1].prompt
    invoke("approve", "rain", gate, shown_revision(runner))
    replacement = replacement_positioning(channel)
    revision = approve_positioning(channel, runner, replacement)

    invoke("g1", "switch", "rain", revision, "--return-to", gate)
    calls = list(adapter.calls)
    assert f"Waiting for gate {gate!r}" in invoke("tick", "rain")
    assert adapter.calls == calls

    (review_pack / "rubric.md").write_text("Flag unsupported facts.\n")
    assert f"Waiting for gate {gate!r}" in invoke("tick", "rain")
    assert adapter.calls == [*calls, "reviewer"]
    assert note not in adapter.reviews[-1].prompt
    assert replacement in adapter.reviews[-1].prompt


def test_switch_requires_restoring_missing_cross_reviewed_script(channel, tmp_path, review_pack, adapter):
    runner = CliRunner()
    start_video(tmp_path, runner)
    gate = "script-review"
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"
    final = video / "artifacts/finish/final.md"

    ready = runner.invoke(main, ["tick", "rain"])
    assert ready.exit_code == 0, ready.output
    old_revision = shown_revision(runner)
    approved = runner.invoke(main, ["approve", "rain", gate, old_revision])
    assert approved.exit_code == 0, approved.output
    rendered = runner.invoke(main, ["tick", "rain"])
    assert rendered.exit_code == 0, rendered.output
    original = script.read_bytes()
    assert final.read_bytes() == original

    revision = approve_positioning(channel, runner, replacement_positioning(channel))
    switched = runner.invoke(main, ["g1", "switch", "rain", revision, "--return-to", gate])
    assert switched.exit_code == 0, switched.output
    script.unlink()

    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1, blocked.output
    assert "Restore the approved artifacts or start a new video." in blocked.output
    assert not script.exists()
    assert adapter.calls == ["maker", "reviewer"]
    for args in [["gate", "show", "rain"], ["status", "rain"]]:
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        assert "script-review (write): blocked" in result.output
        assert "Missing artifacts: artifacts/write/script.md" in result.output

    script.write_bytes(original)
    ready = runner.invoke(main, ["tick", "rain"])
    assert ready.exit_code == 0, ready.output
    assert "Waiting for gate 'script-review'" in ready.output
    new_revision = shown_revision(runner)
    assert new_revision != old_revision
    approved = runner.invoke(main, ["approve", "rain", gate, new_revision])
    assert approved.exit_code == 0, approved.output
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert final.read_bytes() == original
    assert adapter.calls == ["maker", "reviewer"]


@pytest.mark.parametrize("approval_origin", ["legacy", "initial", "previous-switch"])
def test_switch_recovers_restored_script_after_exhausted_retries(
    channel, tmp_path, review_pack, adapter, approval_origin
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    gate = "script-review"
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"
    final = video / "artifacts/finish/final.md"

    def invoke(*args):
        result = runner.invoke(main, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    def switch():
        revision = approve_positioning(channel, runner, replacement_positioning(channel))
        invoke("g1", "switch", "rain", revision, "--return-to", gate)

    if approval_origin == "previous-switch":
        switch()
    invoke("tick", "rain")
    approved_revision = shown_revision(runner)
    invoke("approve", "rain", gate, approved_revision)
    approved_script = script.read_bytes()
    if approval_origin == "legacy":
        state = VideoState.load(video)
        state.gates[gate].approved_output = None
        state.save(video)
    if approval_origin == "previous-switch":
        switch()
        (review_pack / "rubric.md").write_text("Check typos, too.\n")
        adapter.review_for = lambda number, copies: {"defects": [defect("typo", "script")]}
        assert "Waiting for gate 'script-review'" in invoke("tick", "rain")
        assert adapter.calls == ["maker", "reviewer", "reviewer"]
    script.unlink()

    adapter.maker_exit = 5
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    assert not final.exists()

    script.write_text("Not the approved script.\n")
    switch()
    (review_pack / "rubric.md").write_text("Check the restored narration.\n")
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    assert script.read_text() == "Not the approved script.\n"
    assert not final.exists()

    calls = list(adapter.calls)
    script.write_bytes(approved_script)
    assert "Waiting for gate 'script-review'" in invoke("tick", "rain")
    assert adapter.calls == [*calls, "reviewer"]
    assert not final.exists()
    new_revision = shown_revision(runner)
    assert new_revision != approved_revision
    refused = runner.invoke(main, ["approve", "rain", gate, approved_revision])
    assert refused.exit_code == 1, refused.output
    invoke("approve", "rain", gate, new_revision)
    invoke("tick", "rain")
    assert final.read_bytes() == approved_script
    assert adapter.calls == [*calls, "reviewer"]


def test_switch_does_not_recover_approved_output_under_a_new_fingerprint(
    channel, tmp_path, review_pack, adapter
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    script.chmod(0o755)
    original = script.read_bytes()
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output

    # The next successful execution produces the same bytes with a different mode.
    (video / "brief.md").write_text("Rain against the windows.\n")
    remade = runner.invoke(main, ["tick", "rain"])
    assert remade.exit_code == 0, remade.output
    assert script.read_bytes() == original
    assert not (script.stat().st_mode & 0o100)
    script.unlink()

    adapter.maker_exit = 5
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    revision = approve_positioning(channel, runner, replacement_positioning(channel))
    switched = runner.invoke(main, ["g1", "switch", "rain", revision, "--return-to", "script-review"])
    assert switched.exit_code == 0, switched.output
    script.write_bytes(original)
    script.chmod(0o755)

    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1, blocked.output
    assert "retries exhausted" in blocked.output
    assert not (video / "artifacts/finish/final.md").exists()


def test_retry_item_survives_a_review_round_in_the_same_tick(channel, tmp_path, review_pack, adapter):
    # A reviewed stage cannot use foreach or collections, but it can build on a
    # stage that does. A round walks the pipeline again; the retry runs once.
    (review_pack / "scenes.yaml").write_text("- {id: intro, data: {}}\n- {id: end, data: {}}\n")
    (review_pack / "render.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "item = json.loads(Path(os.environ['REEL_ITEM']).read_text())['id']\n"
        "with Path('render-log').open('a') as log: log.write(item + '\\n')\n"
        "if Path('fail-' + item).exists(): raise SystemExit('render unavailable')\n"
        "(Path(os.environ['REEL_STAGING']) / 'clip.txt').write_text(item)\n"
    )
    scenes = [
        {
            "id": "plan",
            "executor": "command",
            "command": ["sh", "-c", 'cp scenes.yaml "$REEL_STAGING/scenes.yaml"'],
            "uses": ["scenes.yaml"],
            "produces": {"scene-list": {"path": "scenes.yaml"}},
        },
        {
            "id": "render",
            "executor": "command",
            "command": ["python3", "render.py"],
            "uses": ["render.py"],
            "foreach": {"artifact": "scene-list", "format": "yaml"},
            "produces": {"clip": {"path": "clip.txt"}},
        },
        {
            "id": "cut",
            "executor": "command",
            "command": ["sh", "-c", 'echo "$REEL_COLLECTIONS" > "$REEL_STAGING/cut.txt"'],
            "needs_collections": ["clip"],
            "produces": {"cut": {"path": "cut.txt"}},
        },
    ]
    maker = maker_stage()
    maker["needs"].append("cut")
    write_pack(channel, [*scenes, maker, reviewer_stage(), finish_stage()])
    set_max_retries(channel, 0)
    adapter.drafts = ["A script about rain.\n", "A script about storms.\n"]
    adapter.review_for = lambda number, copies: {
        "defects": [defect(status="open" if number == 1 else "resolved")]
    }
    runner = CliRunner()
    start_video(tmp_path, runner)
    fault = review_pack / "fail-end"
    fault.touch()
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "render[end]: failed (1/1; retries exhausted)" in failed.output
    fault.unlink()

    result = runner.invoke(main, ["tick", "rain", "--retry-item", "render[end]"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    assert adapter.calls == ["maker", "reviewer", "maker", "reviewer"]
    assert (review_pack / "render-log").read_text().splitlines() == ["intro", "end", "end"]
    assert cross_review(channel).rounds == 1
