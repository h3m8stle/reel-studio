import json
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from pipeline_helpers import approve_positioning, replacement_positioning, set_max_retries, start_video
from test_boundary_review import tighten
from test_cross_review import reviewer_stage, write_pack
from test_media import approve, git, invoke

from reel.agents import AGENT_ADAPTERS, CodexAdapter
from reel.cli import main


class VideoReviewer:
    reads_images = True

    def __init__(self):
        self.calls = []
        self.defects = lambda number: []
        self.cannot_judge = []
        self.exit_code = 0

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        context = json.loads(
            prompt.split("Stage context (JSON):\n", 1)[1].split("\n\nChannel identity", 1)[0]
        )
        self.calls.append(context)
        assert set(context["inputs"]) == {"brief", "evidence"}
        evidence = Path(context["inputs"]["evidence"])
        assert images == (evidence / "sheet-1.png",)
        assert images[0].read_bytes().startswith(b"\x89PNG")
        assert not images[0].stat().st_mode & 0o222
        review = {"defects": self.defects(len(self.calls)), "cannot_judge": self.cannot_judge}
        (work / "review.json").write_text(json.dumps(review))
        return self.exit_code


@pytest.fixture
def video_review(channel, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is needed for the video review fixture")
    pack = channel / "packs" / "demo"
    (pack / "review.md").write_text("Review the evidence.\n")
    (pack / "rubric.md").write_text("Flag distracting frames.\n")
    (pack / "severities.yaml").write_text("severities:\n  bad-frame: major\n  missing: blocker\n")
    (pack / "narration.json").write_text('[{"start_ms": 0, "end_ms": 1000, "text": "Rain falls."}]\n')
    (pack / "subtitles.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nRain falls.\n")
    (pack / "scene-spans.json").write_text("[]")
    (pack / "extract.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from reel.video_evidence import SceneSpan, extract_evidence\n"
        "data = json.loads(Path('scene-spans.json').read_text())\n"
        "spans = [SceneSpan(**span) for span in data] if data else None\n"
        "extract_evidence(Path(json.loads(os.environ['REEL_INPUTS'])['final']),"
        " Path('narration.json'), Path('subtitles.srt'), Path(os.environ['REEL_STAGING']) / 'evidence',"
        " scene_spans=spans)\n"
    )
    maker = {
        "id": "final",
        "executor": "command",
        "gate": "g3",
        "review": ["extract", "check-script"],
        "command": [
            sys.executable,
            "-c",
            "import os, subprocess; from pathlib import Path; "
            "subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=32x32:r=1', "
            "'-t', '3', '-c:v', 'mpeg4', str(Path(os.environ['REEL_STAGING']) / 'final.mp4')], check=True)",
        ],
        "produces": {"final": {"path": "final.mp4", "media": True}},
    }
    extract = {
        "id": "extract",
        "executor": "command",
        "needs": ["final"],
        "command": [sys.executable, "extract.py"],
        "uses": ["extract.py", "narration.json", "subtitles.srt", "scene-spans.json"],
        "produces": {"evidence": {"path": "evidence", "media": True}},
    }
    review = reviewer_stage()
    review["needs"] = ["evidence"]
    review["rubric"]["targets"] = ["final"]
    stages = [review, maker, extract]
    write_pack(channel, stages)
    adapter = VideoReviewer()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    return stages, adapter


def write_scene_spans(channel, *spans):
    path = channel / "packs/demo/scene-spans.json"
    path.write_text(
        json.dumps([dict(start_ms=start, end_ms=end, target=target) for start, end, target in spans])
    )


def test_scene_map_cannot_authorize_a_whole_stage_repair(tmp_path, channel, video_review):
    _, adapter = video_review
    write_scene_spans(channel, (0, 3000, "final"))
    set_max_retries(channel, 0)
    adapter.defects = lambda number: [defect()]
    runner = CliRunner()
    start_video(tmp_path, runner)

    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 1, tick.output
    assert "unique repair scene" in tick.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "waiting for the owner" in shown
    assert "Review rounds: 0/4" in shown


def test_video_review_receives_extracted_evidence_before_g3(tmp_path, video_review):
    _, adapter = video_review
    runner = CliRunner()
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    start_video(tmp_path, runner)
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g3'" in tick.output
    assert len(adapter.calls) == 1
    shown = runner.invoke(main, ["gate", "show", "rain", "g3"])
    assert shown.exit_code == 0, shown.output
    assert "Cross-review: clear" in shown.output
    assert "Review rounds: 0/4, reviews: 1/5, agent runs: 1/12" in shown.output


def defect(*, target="final", location="tile:1:1", excerpt="00:00.000", status="open"):
    return {
        "code": "bad-frame",
        "location": location,
        "excerpt": excerpt,
        "suggestion": "Use a blue image.",
        "target": target,
        "status": status,
    }


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("normal-agent", "cannot use media artifact"),
        ("unsupported", "cannot read images"),
        ("omp", "cannot read images"),
        ("target", "invalid repair target"),
        ("final-input", "must need only extracted evidence"),
    ],
)
def test_check_rejects_invalid_video_review(channel, video_review, problem, expected):
    stages, adapter = video_review
    reviewer, maker, _ = stages
    if problem == "normal-agent":
        maker.pop("review")
        reviewer.pop("rubric")
    elif problem == "unsupported":
        adapter.reads_images = False
    elif problem == "omp":
        reviewer["agent"] = "omp"
    elif problem == "target":
        reviewer["rubric"]["targets"] = ["extract"]
    else:
        reviewer["needs"] = ["final"]
    write_pack(channel, stages)
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code != 0
    assert expected in result.output


@pytest.mark.parametrize(
    ("bad_defect", "expected"),
    [
        (defect(location="tile:1:9"), "location"),
        (defect(location="time:00:01.000"), "location"),
        (defect(location="narration:0-1000", excerpt="The sun shines."), "excerpt"),
        (defect(target="final[x]"), "target"),
    ],
)
def test_invalid_video_defect_is_not_promoted(tmp_path, channel, video_review, bad_defect, expected):
    _, adapter = video_review
    adapter.defects = lambda number: [bad_defect]
    runner = CliRunner()
    start_video(tmp_path, runner)
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code != 0
    assert expected in tick.output
    assert not (channel / "videos/rain/artifacts/check-script/review.json").exists()


@pytest.fixture
def scene_repairs(tmp_path, channel, video_review):
    stages, adapter = video_review
    reviewer, maker, _ = stages
    reviewer["rubric"]["targets"] = ["scene", "final"]
    count = tmp_path / "scene-runs"
    scenes = {
        "id": "scenes",
        "executor": "command",
        "command": [
            sys.executable,
            "-c",
            "from pathlib import Path; from os import environ; "
            "Path(environ['REEL_STAGING'], 'scenes.json').write_text("
            """'[{"id":"one","data":{}},{"id":"two","data":{}}]')""",
        ],
        "produces": {"scenes": {"path": "scenes.json"}},
    }
    scene = {
        "id": "scene",
        "executor": "command",
        "foreach": {"artifact": "scenes", "format": "json"},
        "command": [
            sys.executable,
            "-c",
            (
                "import json, sys; from os import environ; from pathlib import Path; "
                "item = json.loads(Path(environ['REEL_ITEM']).read_text())['id']; "
                "Path(sys.argv[1]).open('a').write(item + '\\n'); "
                "fix = environ.get('REEL_REVIEW_DEFECTS'); "
                "sys.exit(7) if fix and environ.get('FAIL_SCENE_REPAIR') else None; "
                "assert not fix or json.loads(Path(fix).read_text())[0]['target'] == 'scene[two]'; "
                "Path(environ['REEL_STAGING'], 'color').write_text('blue' if fix else 'red')"
            ),
            str(count),
        ],
        "produces": {"color": {"path": "color"}},
    }
    maker["needs_collections"] = ["color"]
    final_command = maker["command"][2].partition("subprocess.run")[2]
    maker["command"][2] = (
        "import json, os, subprocess; from pathlib import Path; "
        "paths = json.loads(os.environ['REEL_COLLECTIONS']); "
        "item = json.loads(Path(paths['color']).read_text())['items'][1]; "
        "color = 'blue' if os.environ.get('REEL_REVIEW_DEFECTS') else Path(item['path']).read_text(); "
        "subprocess.run"
        + final_command.replace("'color=c=red:s=32x32:r=1'", "f'color=c={color}:s=32x32:r=1'")
    )
    set_max_retries(channel, 0)
    stages = [*stages, scene, scenes]
    write_pack(channel, stages)
    return adapter, count, stages


def test_signed_out_scene_repair_preserves_video_review_budget(tmp_path, channel, scene_repairs, monkeypatch):
    adapter, calls, stages = scene_repairs
    reviewer, _, _, scene, _ = stages
    reviewer["agent"] = "claude"
    monkeypatch.setitem(AGENT_ADAPTERS, "claude", adapter)
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", CodexAdapter())
    del scene["command"]
    scene.update(executor="agent", agent="codex", model="scene-maker", prompt="review.md")
    write_pack(channel, stages)
    write_scene_spans(channel, (0, 2000, "scene[one]"), (2000, 3000, "scene[two]"))
    adapter.defects = lambda number: [
        defect(
            target="scene[two]",
            location="time:00:02.000",
            excerpt="00:02.000",
            status="open" if number == 1 else "resolved",
        )
    ]
    calls.touch()
    executable = tmp_path / "codex"
    executable.write_text(
        f"""#!{sys.executable}
import os
import sys
from pathlib import Path

calls = Path({str(calls)!r})
repair = len(calls.read_text().splitlines()) >= 2
if sys.argv[-2:] == ["login", "status"]:
    if repair and os.environ.get("TEST_CODEX_SIGNED_OUT"):
        sys.exit(1)
    print("Logged in using ChatGPT")
    sys.exit(0)

sys.stdin.read()
color = "blue" if repair else "red"
with calls.open("a") as log:
    print(color, file=log)
Path("color").write_text(color)
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    runner = CliRunner()
    start_video(tmp_path, runner)
    with monkeypatch.context() as signed_out:
        signed_out.setenv("TEST_CODEX_SIGNED_OUT", "1")
        denied = [runner.invoke(main, ["tick", "rain"]) for _ in range(13)]

    dispatched_while_signed_out = calls.read_text().splitlines()
    resumed = runner.invoke(main, ["tick", "rain"])
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Cross-review: clear" in shown, shown
    assert "Review rounds: 1/4, reviews: 2/5, agent runs: 3/12" in shown
    for attempt in denied:
        assert attempt.exit_code == 1, attempt.output
        assert "scene[two]: failed (0/1): Codex requires a ChatGPT login" in attempt.output
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'g3'" in resumed.output
    assert dispatched_while_signed_out == ["red", "red"]
    assert calls.read_text().splitlines() == ["red", "red", "blue"]


@pytest.mark.parametrize("proof", ["missing", "wrong-scene", "waiver", "unreadable", "removed"])
def test_retry_item_rechecks_saved_authorization(tmp_path, channel, scene_repairs, monkeypatch, proof):
    adapter, count, _ = scene_repairs
    write_scene_spans(channel, (0, 2000, "scene[one]"), (2000, 3000, "scene[two]"))
    monkeypatch.setenv("FAIL_SCENE_REPAIR", "1")
    adapter.defects = lambda number: [defect(target="scene[two]", location="tile:1:2", excerpt="00:02.000")]
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert "status 7" in failed.output
    before = count.read_bytes()
    monkeypatch.delenv("FAIL_SCENE_REPAIR")

    # Simulate older saved batches without proof or with an unvalidated anchor.
    path = channel / "videos/rain/state.json"
    state = json.loads(path.read_bytes())
    record = state["gates"]["g3"]["cross_review"]
    if proof == "unreadable":
        sheet = path.parent / "artifacts/extract/evidence/sheet-1.png"
        sheet.rename(tmp_path / "sheet.png")
        sheet.symlink_to(tmp_path / "sheet.png")
    elif proof == "removed":
        items = path.parent / "artifacts/scenes/scenes.json"
        items.write_text('[{"id":"one","data":{}},{"id":"three","data":{}}]')
    elif proof == "wrong-scene":
        record["pending_defects"][0].update(location="tile:1:1", excerpt="00:00.000")
    elif proof == "waiver":
        record["waived_media_revision"] = record.pop("media_revision")
    else:
        del record["media_revision"]
    path.write_text(json.dumps(state))
    retry = runner.invoke(main, ["tick", "rain", "--retry-item", "scene[two]"])
    assert retry.exit_code == 1
    assert "Cannot retry scene[two]" in retry.output
    assert count.read_bytes() == before
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "nothing to approve" in shown
    assert "Reject the gate" in shown


def test_resume_extraction_after_repair_replaced_final(tmp_path, channel, scene_repairs, monkeypatch):
    adapter, count, stages = scene_repairs
    write_scene_spans(channel, (0, 2000, "scene[one]"), (2000, 3000, "scene[two]"))
    set_max_retries(channel, 1)
    extract = next(stage for stage in stages if stage["id"] == "extract")
    extract["command"] = [
        sys.executable,
        "-c",
        "import os, runpy, sys; sys.exit(7) if os.getenv('FAIL_EXTRACT') else runpy.run_path('extract.py')",
    ]
    write_pack(channel, stages)

    def judge(number):
        if number == 1:
            monkeypatch.setenv("FAIL_EXTRACT", "1")
        return [
            defect(
                target="scene[two]",
                location="tile:1:2",
                excerpt="00:02.000",
                status="open" if number == 1 else "resolved",
            )
        ]

    adapter.defects = judge
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert "Stage 'extract' failed" in failed.output
    monkeypatch.delenv("FAIL_EXTRACT")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")
    assert count.read_text().splitlines() == ["one", "two", "two"]
    assert len(adapter.calls) == 2


@pytest.mark.parametrize("kind", ["narration", "subtitle"])
@pytest.mark.parametrize("scene_map", [False, True], ids=["no-map", "mapped"])
@pytest.mark.parametrize("target", ["scene[two]", "final"], ids=["item", "stage"])
def test_video_cue_repair_requires_a_stage_target(tmp_path, channel, scene_repairs, kind, scene_map, target):
    adapter, count, _ = scene_repairs
    if scene_map:
        write_scene_spans(channel, (0, 2000, "scene[one]"), (2000, 3000, "scene[two]"))
    location = f"{kind}:0-1000"
    adapter.defects = lambda number: [
        defect(
            target=target,
            location=location,
            excerpt="Rain falls.",
            status="open" if number == 1 else "resolved",
        )
    ]
    runner = CliRunner()
    start_video(tmp_path, runner)
    tick = runner.invoke(main, ["tick", "rain"])

    assert count.read_text().splitlines() == ["one", "two"]
    if target == "final":
        assert tick.exit_code == 0, tick.output
        assert "Waiting for gate 'g3'" in tick.output
        shown = invoke(runner, "gate", "show", "rain", "g3")
        assert "Review rounds: 1/4, reviews: 2/5" in shown
        assert "Cross-review: clear" in shown
    else:
        assert tick.exit_code == 1, tick.output
        assert location in tick.output
        assert "requires an indexed frame" in tick.output
        assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
        assert "waiting for the owner" in invoke(runner, "gate", "show", "rain", "g3")


@pytest.mark.parametrize(
    ("first_end", "second_start", "target", "code", "error"),
    [
        pytest.param(2000, 2000, "scene[two]", "bad-frame", None, id="boundary-without-caption"),
        pytest.param(2000, 2000, "scene[one]", "bad-frame", "belongs to 'scene[two]'", id="wrong-side"),
        pytest.param(1500, 2500, "scene[two]", "bad-frame", "unique repair scene", id="gap"),
        pytest.param(2500, 1500, "scene[two]", "bad-frame", "unique repair scene", id="overlap"),
        pytest.param(None, None, "scene[two]", "bad-frame", "unique repair scene", id="no-map"),
        pytest.param(None, None, "final", "bad-frame", "unique repair scene", id="no-map-stage"),
        pytest.param(2000, 2000, "final", "missing", "belongs to 'scene[two]'", id="whole-stage"),
    ],
)
def test_video_review_repairs_only_targeted_scene_and_handoff_resumes(
    tmp_path, channel, scene_repairs, monkeypatch, first_end, second_start, target, code, error
):
    adapter, count, stages = scene_repairs
    if first_end is not None:
        write_scene_spans(channel, (0, first_end, "scene[one]"), (second_start, 3000, "scene[two]"))
    # The frame is between captions; only the rendered scene map identifies its target.
    adapter.defects = lambda number: [
        dict(
            defect(
                target=target,
                location="time:00:02.000",
                excerpt="00:02.000",
                status="open" if number == 1 else "resolved",
            ),
            code=code,
        )
    ]
    runner = CliRunner()
    start_video(tmp_path, runner)
    tick = runner.invoke(main, ["tick", "rain"])
    if error is not None:
        assert tick.exit_code == 1, tick.output
        assert "00:02.000" in tick.output
        assert error in tick.output
        assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
        assert "waiting for the owner" in invoke(runner, "gate", "show", "rain", "g3")
        assert count.read_text().splitlines() == ["one", "two"]
        return
    assert tick.exit_code == 0, tick.output
    assert tick.stdout == "Waiting for gate 'g3'. Run reel gate show to review it.\n"
    assert [line for line in tick.stderr.splitlines() if not line.startswith("Finished ")] == [
        "Starting scenes",
        "Starting scene[one] 1/2",
        "Starting scene[two] 2/2",
        "Starting final",
        "Starting extract",
        "Starting check-script",
        "check-script requested repair for scene[two]",
        "Starting scene[two] 2/2",
        "Starting final",
        "Starting extract",
        "Starting check-script",
    ]
    assert count.read_text().splitlines() == ["one", "two", "two"]
    assert len(adapter.calls) == 2
    shown = runner.invoke(main, ["gate", "show", "rain", "g3"])
    assert "Review rounds: 1/4, reviews: 2/5, agent runs: 2/12" in shown.output
    assert "Cross-review: clear" in shown.output

    approve(runner, "g3")
    state = channel / "videos/rain/state.json"
    approved = state.read_bytes()
    # The intact review stays valid even after changing its rubric and model.
    (channel / "packs/demo/rubric.md").write_text("Use a new rubric.\n")
    stages[0]["model"] = "new-reviewer"
    write_pack(channel, stages)
    replace = Path.replace

    def interrupt(path, destination):
        if destination == state:
            raise KeyboardInterrupt
        return replace(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        interrupted = runner.invoke(main, ["handoff", "rain"])
        assert interrupted.exit_code == 1, interrupted.output
        assert "Aborted!" in interrupted.output
    assert state.read_bytes() == approved
    invoke(runner, "handoff", "rain")
    receipt = json.loads(state.read_bytes())["handoff"]
    assert receipt["g3_revision"] == json.loads(approved)["gates"]["g3"]["approved_revision"]
    assert receipt["path"] == "artifacts/final/final.mp4"
    assert len(adapter.calls) == 2
    assert count.read_text().splitlines() == ["one", "two", "two"]


@pytest.mark.parametrize(
    ("change", "accept_defects"), [("delete", False), ("edit", False), ("edit", True), ("symlink", False)]
)
def test_g3_requires_restoring_its_bound_review(tmp_path, channel, video_review, change, accept_defects):
    _, adapter = video_review
    if accept_defects:
        adapter.defects = lambda number: [defect()]
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    if accept_defects:
        shown = invoke(runner, "gate", "show", "rain", "g3")
        revision = next(
            line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
        )
        invoke(runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Frame checked.")
    else:
        approve(runner, "g3")

    video = channel / "videos/rain"
    review = video / "artifacts/check-script/review.json"
    original = review.read_bytes()
    changed = None
    if change == "edit":
        # The same verdict from different bytes is not the approved file.
        changed = original + b"\n"
        review.write_bytes(changed)
    else:
        review.unlink()
        if change == "symlink":
            changed = original
            backup = review.with_name("backup.json")
            backup.write_bytes(original)
            review.symlink_to(backup.name)
    state = video / "state.json"
    before = state.read_bytes()
    approved = json.loads(before)["gates"]["g3"]["approved_revision"]
    calls = len(adapter.calls)

    status = invoke(runner, "status", "rain")
    assert "check-script: complete" not in status
    assert "g3 (final): blocked" in status
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "g3 (final): blocked" in shown
    assert "Restore the approved G3 review file" in shown
    for command in ("tick", "handoff"):
        result = runner.invoke(main, [command, "rain"])
        assert result.exit_code == 1, result.output
        assert "Restore the approved G3 review file" in result.output
    assert state.read_bytes() == before
    assert review.is_symlink() == (change == "symlink")
    assert (review.read_bytes() if review.exists() else None) == changed

    review.unlink(missing_ok=True)
    review.write_bytes(original)
    assert "g3 (final): approved" in invoke(runner, "status", "rain")
    assert "is complete" in invoke(runner, "tick", "rain")
    invoke(runner, "handoff", "rain")
    assert json.loads(state.read_bytes())["handoff"]["g3_revision"] == approved
    assert len(adapter.calls) == calls


def test_g3_requires_a_new_approval_when_final_or_its_evidence_changes(tmp_path, channel, video_review):
    _, adapter = video_review
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    approve(runner, "g3")
    original = invoke(runner, "gate", "show", "rain", "g3")
    revision = next(
        line.removeprefix("Revision: ") for line in original.splitlines() if line.startswith("Revision: ")
    )

    final = channel / "videos/rain/artifacts/final/final.mp4"
    original_sheet = channel / "videos/rain/artifacts/extract/evidence/sheet-1.png"
    sheet = original_sheet.read_bytes()
    # An MP4 free box changes the final without changing the frames or review verdict.
    with final.open("ab") as media:
        media.write(b"\0\0\0\x08free")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert original_sheet.read_bytes() == sheet
    assert len(adapter.calls) == 2
    assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")
    stale = runner.invoke(main, ["approve", "rain", "g3", revision])
    assert stale.exit_code != 0, stale.output
    approve(runner, "g3")

    evidence = channel / "videos/rain/artifacts/extract/evidence"
    (evidence / "subtitles.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nRain falls.\n\n")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert len(adapter.calls) == 3


def test_changed_final_gets_fresh_review_after_accepting_a_stopped_repair(tmp_path, channel, video_review):
    stages, adapter = video_review
    _, maker, _ = stages
    maker["command"][2] = (
        "import os\nif 'REEL_REVIEW_DEFECTS' in os.environ:\n    raise SystemExit(7)\n" + maker["command"][2]
    )
    set_max_retries(channel, 0)
    write_pack(channel, stages)
    adapter.defects = lambda number: [defect()] if number == 1 else []
    runner = CliRunner()
    start_video(tmp_path, runner)

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "exited with status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "repair_failed" in shown
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    invoke(runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Frame checked.")
    assert "is complete" in invoke(runner, "tick", "rain")
    assert len(adapter.calls) == 1
    approved = invoke(runner, "gate", "show", "rain", "g3")
    assert "Accepted by owner: bad-frame '00:00.000' at tile:1:1 (target: final) (Frame checked.)" in approved
    approved_revision = next(
        line.removeprefix("Revision: ") for line in approved.splitlines() if line.startswith("Revision: ")
    )

    final = channel / "videos/rain/artifacts/final/final.mp4"
    with final.open("ab") as media:
        media.write(b"\0\0\0\x08free")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert len(adapter.calls) == 2
    assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")
    stale = runner.invoke(main, ["approve", "rain", "g3", approved_revision])
    assert stale.exit_code == 1, stale.output
    assert "does not match the requested revision" in stale.output
    approve(runner, "g3")
    invoke(runner, "handoff", "rain")


def test_clone_rebuilds_evidence_without_launching_the_reviewer(tmp_path, channel, monkeypatch, video_review):
    _, adapter = video_review
    runner = CliRunner()
    start_video(tmp_path, runner)
    invoke(runner, "tick", "rain")
    approve(runner, "g3")
    expected = "videos/rain/artifacts/extract/evidence/sheet-1.png"
    git(channel, "add", "--all")
    assert expected not in git(channel, "ls-files").splitlines()
    git(
        channel, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit", "-m", "Save channel"
    )
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--", str(channel), str(clone))
    assert not (clone / expected).exists()
    monkeypatch.chdir(clone)

    assert "Waiting for gate" not in invoke(runner, "tick", "rain")
    assert (clone / expected).read_bytes() == (channel / expected).read_bytes()
    assert "g3 (final): approved" in invoke(runner, "status", "rain")
    assert len(adapter.calls) == 1


def test_g3_escalates_open_defects_and_requires_explicit_acceptance(tmp_path, video_review):
    _, adapter = video_review
    adapter.defects = lambda number: [defect()]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "no_progress" in shown
    assert "Blocking defect: [major] bad-frame at tile:1:1" in shown
    assert "Review rounds: 1/4, reviews: 1/5, agent runs: 1/12" in shown
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    rejected = runner.invoke(main, ["approve", "rain", "g3", revision])
    assert rejected.exit_code != 0
    assert "--accept-defects" in rejected.output
    invoke(
        runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Frame checked manually."
    )
    assert "Accepted by owner:" in invoke(runner, "gate", "show", "rain", "g3")


def test_g3_stops_after_five_reviews_and_four_repairs(tmp_path, channel, video_review):
    stages, adapter = video_review
    final = stages[1]
    sequence = tmp_path / "final-sequence"
    sequence.write_bytes(bytes(range(5)))
    final["command"].append(str(sequence))
    final["command"][2] += (
        "; output = Path(os.environ['REEL_STAGING']) / 'final.mp4'; "
        "import sys; sequence = Path(sys.argv[1]); numbers = sequence.read_bytes(); "
        "output.open('ab').write(b'\\0\\0\\0\\x09free' + numbers[:1]); "
        "sequence.write_bytes(numbers[1:])"
    )
    write_pack(channel, stages)
    excerpts = ("Rain", "Rain falls", "falls.", "Rain falls.", "falls")

    def verdict(number):
        current = defect(location="narration:0-1000", excerpt=excerpts[number - 1])
        current["severity"] = "blocker"
        if number == 1:
            return [current]
        old = defect(location="narration:0-1000", excerpt=excerpts[number - 2], status="resolved")
        old["severity"] = "blocker"
        return [old, current]

    adapter.defects = verdict
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "round_cap" in shown
    assert "Review rounds: 4/4, reviews: 5/5, agent runs: 5/12" in shown
    assert len(adapter.calls) == 5


def test_codex_receives_a_local_image_and_keeps_the_gate_guard(tmp_path, monkeypatch, video_review):
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(
        f"""#!{sys.executable}
import os
import subprocess
import sys
from pathlib import Path

assert os.environ["REEL_IN_STAGE"] == "1"
if sys.argv[-2:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)
assert sys.argv[-2:] == ["--", "-"]
assert 'shell_environment_policy.set.REEL_IN_STAGE="1"' in sys.argv
image, = [value.removeprefix("--image=") for value in sys.argv if value.startswith("--image=")]
assert Path(image).read_bytes().startswith(b"\\x89PNG")
for action in ("approve", "reject"):
    arguments = [sys.executable, "-c", "from reel.cli import main; main()", action, "rain", "g3", "x"]
    if action == "reject":
        arguments.extend(("--note", "No"))
    result = subprocess.run(arguments, capture_output=True, text=True, check=False)
    assert result.returncode and "from inside a Reel stage" in result.stderr, result.stderr
sys.stdin.read()
Path("review.json").write_text('{{"defects":[]}}')
"""
    )
    fake_codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", CodexAdapter())
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")


def test_g3_counts_failed_judge_attempts_toward_twelve_agent_runs(tmp_path, channel, video_review):
    _, adapter = video_review
    adapter.exit_code = 7
    set_max_retries(channel, 20)
    runner = CliRunner()
    start_video(tmp_path, runner)
    for _ in range(12):
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
        assert "exited with status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "run_cap" in shown
    assert "Review rounds: 0/4, reviews: 0/5, agent runs: 12/12" in shown
    assert len(adapter.calls) == 12
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    invoke(
        runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Video checked manually."
    )
    assert "Video 'rain' is complete" in invoke(runner, "tick", "rain")
    assert len(adapter.calls) == 12


def test_run_cap_stays_visible_if_foreach_repair_cannot_finish(tmp_path, channel, video_review):
    stages, adapter = video_review
    reviewer, maker, _ = stages
    reviewer["rubric"]["targets"] = ["scenes"]
    scenes = {
        "id": "scenes",
        "executor": "command",
        "command": [
            sys.executable,
            "-c",
            (
                "import json; from pathlib import Path; from os import environ; "
                "changed = 'REEL_REVIEW_DEFECTS' in environ; "
                "items = [{'id': str(i), 'data': {'fix': changed}} for i in range(12)]; "
                "Path(environ['REEL_STAGING'], 'scenes.json').write_text(json.dumps(items))"
            ),
        ],
        "produces": {"scenes": {"path": "scenes.json"}},
    }
    scene = {
        "id": "scene",
        "executor": "agent",
        "agent": "codex",
        "model": "scene-maker",
        "prompt": "review.md",
        "foreach": {"artifact": "scenes", "format": "json"},
        "produces": {"scene": {"path": "scene.md"}},
    }
    calls = []
    judge = adapter.run

    def make_or_judge(model, prompt, work, log, lock_fd, *, images=()):
        if model == "scene-maker":
            calls.append(model)
            (work / "scene.md").write_text("A scene.\n")
            return 0
        return judge(model, prompt, work, log, lock_fd, images=images)

    adapter.run = make_or_judge
    adapter.defects = lambda number: [defect(target="scenes")]
    maker["needs_collections"] = ["scene"]
    write_pack(channel, [*stages, scene, scenes])
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert len(calls) == 12 + 11
    assert len(adapter.calls) == 1
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "run_cap" in shown
    assert "nothing to approve" in shown
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    invoke(runner, "reject", "rain", "g3", revision, "--note", "Finish scene repairs.")
    adapter.defects = lambda number: []
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")
    assert len(calls) == 24
    assert len(adapter.calls) == 2


@pytest.mark.parametrize("same_pin", [False, True])
@pytest.mark.parametrize("foreach", [False, True])
def test_g1_switch_returns_to_g2_before_a_stopped_g3_repair(
    tmp_path, channel, video_review, foreach, same_pin
):
    stages, adapter = video_review
    reviewer, final, _ = stages
    target = "scene[one]" if foreach else "scene"
    reviewer["rubric"]["targets"] = ["scene"]
    final["needs"] = ["script"] if foreach else ["scene", "script"]
    scene = {
        "id": "scene",
        "executor": "command",
        "command": [
            "sh",
            "-c",
            'if [ -n "${REEL_REVIEW_DEFECTS:-}" ]; then exit 7; fi; '
            'printf "Preserved scene\\n" > "$REEL_STAGING/scene.md"',
        ],
        "produces": {"scene": {"path": "scene.md"}},
    }
    script = {
        "id": "script",
        "executor": "command",
        "gate": "g2",
        "review": "check-g2",
        "command": ["sh", "-c", 'printf "Rain script\\n" > "$REEL_STAGING/script.md"'],
        "produces": {"script": {"path": "script.md"}},
    }
    script_rubric = channel / "packs/demo/script-rubric.md"
    script_rubric.write_text("Review the script.\n")
    text_review = reviewer_stage()
    text_review.update(id="check-g2", model="script-reviewer", uses=["script-rubric.md", "severities.yaml"])
    text_review["rubric"]["criteria"] = "script-rubric.md"
    text_review["produces"] = {"script-review": {"path": "review.json"}}
    pipeline = [scene, script, text_review, *stages]
    if foreach:
        write_scene_spans(channel, (0, 3000, target))
        scene["foreach"] = {"artifact": "scenes", "format": "json"}
        script["needs"] = ["scenes"]  # Run the independent scene stage before G2.
        final["needs_collections"] = ["scene"]
        pipeline.insert(
            0,
            {
                "id": "plan",
                "executor": "command",
                "command": [
                    "sh",
                    "-c",
                    'printf \'%s\' "$1" > "$REEL_STAGING/scenes.json"',
                    "sh",
                    json.dumps([{"id": "one", "data": {}}]),
                ],
                "produces": {"scenes": {"path": "scenes.json"}},
            },
        )
    write_pack(channel, pipeline)
    judge = adapter.run

    def judge_script_or_final(model, prompt, work, log, lock_fd, *, images=()):
        if model == "script-reviewer":
            (work / "review.json").write_text('{"defects": []}')
            return 0
        return judge(model, prompt, work, log, lock_fd, images=images)

    adapter.run = judge_script_or_final
    adapter.defects = lambda number: [defect(target=target)]
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g2'" in invoke(runner, "tick", "rain")
    approve(runner, "g2")
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "exited with status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    g3 = invoke(runner, "gate", "show", "rain", "g3")
    old_g3_ticket = g3.split("Revision: ", 1)[1].splitlines()[0]

    script_rubric.write_text("Review the script's accuracy.\n")
    original = (channel / "g1/positioning.yaml").read_text()
    revision = approve_positioning(channel, runner, replacement_positioning(channel))
    if same_pin:
        revision, review_id, _ = tighten(channel, runner, baseline=revision, dossier=original)
        invoke(runner, "g1", "review", "hold", review_id, "rain")
        invoke(runner, "g1", "switch", "rain", revision, "--return-to", "g2", "--review", review_id)
    else:
        invoke(runner, "g1", "switch", "rain", revision, "--return-to", "g2")
    assert "g2 (script): upcoming" in invoke(runner, "status", "rain")
    assert "g3 (final): upcoming" in invoke(runner, "gate", "show", "rain", "g3")
    refused = runner.invoke(
        main, ["approve", "rain", "g3", old_g3_ticket, "--accept-defects", "--reason", "Reviewed manually."]
    )
    assert refused.exit_code == 1, refused.output
    assert "is not the gate waiting for review" in refused.output
    if foreach:
        retry = runner.invoke(main, ["tick", "rain", "--retry-item", target])
        assert retry.exit_code == 1, retry.output
        assert "Cannot retry scene[one]: resolve reopened gate 'g2' first." in retry.output
    assert "Waiting for gate 'g2'" in invoke(runner, "tick", "rain")
    assert "g2 (script): waiting" in invoke(runner, "gate", "show", "rain")
    approve(runner, "g2")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "repair_failed" in invoke(runner, "gate", "show", "rain", "g3")
    scene_dir = channel / "videos/rain/artifacts/scene"
    artifact = scene_dir / ("items/one/scene.md" if foreach else "scene.md")
    assert artifact.read_text() == "Preserved scene\n"
    assert len(adapter.calls) == 1


def test_reviewer_does_not_receive_extra_files_in_evidence(tmp_path, channel, video_review):
    _, adapter = video_review
    extractor = channel / "packs/demo/extract.py"
    with extractor.open("a") as script:
        script.write(
            "from shutil import copyfile\n"
            "copyfile(json.loads(os.environ['REEL_INPUTS'])['final'], "
            "Path(os.environ['REEL_STAGING']) / 'evidence' / 'final.mp4')\n"
        )
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "Expected only the indexed contact sheets and timed text" in failed.output
    assert not adapter.calls


@pytest.mark.parametrize(
    ("retries", "failures", "escalation"),
    [
        (0, 1, "reviewer_failed"),
        (20, 11, "run_cap"),
    ],
)
def test_g3_cannot_approve_promoted_repair_until_reviewed(
    tmp_path, channel, video_review, retries, failures, escalation
):
    stages, adapter = video_review
    final = stages[1]
    final["command"][2] += (
        "; output = Path(os.environ['REEL_STAGING']) / 'final.mp4'; "
        "output.open('ab').write(b'\\0\\0\\0\\x08free' if 'REEL_REVIEW_DEFECTS' in os.environ else b'')"
    )
    set_max_retries(channel, retries)
    write_pack(channel, stages)
    adapter.defects = lambda number: [defect()]
    original_run = adapter.run

    def fail_after_first_review(*args, **kwargs):
        status = original_run(*args, **kwargs)
        return 7 if len(adapter.calls) > 1 else status

    adapter.run = fail_after_first_review
    runner = CliRunner()
    start_video(tmp_path, runner)
    for _ in range(failures):
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
        assert "status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert escalation in shown
    assert "Blocking defect: [major] bad-frame" in shown
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    denied = runner.invoke(
        main, ["approve", "rain", "g3", revision, "--accept-defects", "--reason", "Checked."]
    )
    assert denied.exit_code == 1, denied.output
    assert "nothing to approve" in denied.output
    assert "promoted video repair has no successful review" in denied.output
    invoke(runner, "reject", "rain", "g3", revision, "--note", "Review the repaired final.")
    adapter.run = original_run
    adapter.defects = lambda number: []
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")


def test_g3_reject_restores_extractor_retries_after_a_promoted_repair(
    tmp_path, channel, monkeypatch, video_review
):
    stages, adapter = video_review
    _, final, extract = stages
    final["command"][2] += (
        "; output = Path(os.environ['REEL_STAGING']) / 'final.mp4'; "
        "output.open('ab').write(b'\\0\\0\\0\\x08free' if os.getenv('REEL_TEST_REPAIR') else b'')"
    )
    extract["command"] = [
        sys.executable,
        "-c",
        "import os, runpy, sys; "
        "sys.exit(7) if os.getenv('REEL_TEST_REPAIR') == 'fail' else runpy.run_path('extract.py')",
    ]
    set_max_retries(channel, 0)
    write_pack(channel, stages)

    def judge(number):
        if number == 1:
            monkeypatch.setenv("REEL_TEST_REPAIR", "fail")
            return [defect()]
        return []

    adapter.defects = judge
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "Stage 'extract' failed" in failed.output
    assert "exited with status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "repair_failed" in shown
    assert "agent runs: 1/12" in shown
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    denied = runner.invoke(
        main, ["approve", "rain", "g3", revision, "--accept-defects", "--reason", "Checked manually."]
    )
    assert denied.exit_code == 1, denied.output
    assert "promoted video repair has no successful review" in denied.output

    invoke(runner, "reject", "rain", "g3", revision, "--note", "Regenerate the evidence.")
    # Keep the repaired final byte-identical so a new fingerprint cannot restore retries.
    monkeypatch.setenv("REEL_TEST_REPAIR", "retry")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")
    assert len(adapter.calls) == 2


def test_identical_excerpts_at_different_cues_are_independent_defects(tmp_path, channel, video_review):
    _, adapter = video_review
    narration = channel / "packs/demo/narration.json"
    narration.write_text(
        '[{"start_ms":0,"end_ms":1000,"text":"Rain."},{"start_ms":1000,"end_ms":2000,"text":"Rain."}]\n'
    )
    adapter.defects = lambda number: [
        defect(location="narration:0-1000", excerpt="Rain."),
        defect(location="narration:1000-2000", excerpt="Rain."),
    ]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Blocking defect: [major] bad-frame at narration:0-1000" in shown
    assert "Blocking defect: [major] bad-frame at narration:1000-2000" in shown


def test_video_review_rejects_duplicate_anchors_for_the_same_frame(tmp_path, channel, video_review):
    _, adapter = video_review
    adapter.defects = lambda number: [defect(), defect(location="time:00:00.000")]
    runner = CliRunner()
    start_video(tmp_path, runner)
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "The review file repeats" in failed.output
    assert not (channel / "videos/rain/artifacts/check-script/review.json").exists()


def test_video_review_recognizes_a_carried_frame_after_its_anchor_changes(tmp_path, channel, video_review):
    stages, adapter = video_review
    stages[1]["command"][2] += (
        "; output = Path(os.environ['REEL_STAGING']) / 'final.mp4'; "
        "output.open('ab').write(b'\\0\\0\\0\\x08free' if 'REEL_REVIEW_DEFECTS' in os.environ else b'')"
    )
    write_pack(channel, stages)
    adapter.defects = lambda number: [defect(location="tile:1:1" if number == 1 else "time:00:00.000")]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "no_progress" in shown
    assert "Review rounds: 1/4, reviews: 2/5, agent runs: 2/12" in shown


@pytest.mark.parametrize(
    ("retries", "foreach", "partial", "media_changed", "reject"),
    [
        (20, False, False, False, False),
        (10, False, False, False, False),
        (10, False, False, False, True),
        (10, True, False, False, False),
        (10, True, False, False, True),
        (2, False, False, False, False),
        (2, False, False, False, True),
        (2, True, False, False, False),
        (2, True, False, False, True),
        (2, True, True, False, True),
        (2, True, False, True, True),
    ],
)
def test_g3_recovers_when_repair_runs_out(
    tmp_path, channel, video_review, retries, foreach, partial, media_changed, reject
):
    stages, adapter = video_review
    reviewer, maker, _ = stages
    reviewer["rubric"]["targets"] = ["scene"]
    maker["needs"] = ["scene"]
    scene = {
        "id": "scene",
        "executor": "agent",
        "agent": "codex",
        "model": "scene",
        "prompt": "review.md",
        "produces": {"scene": {"path": "scene.md"}},
    }
    stages_to_write = [*stages, scene]
    if foreach:
        scene["foreach"] = {"artifact": "scenes", "format": "json"}
        maker.pop("needs")
        maker["needs_collections"] = ["scene"]
        items = [{"id": "one", "data": {}}]
        if partial:
            items.append({"id": "two", "data": {}})
            write_scene_spans(channel, (0, 2000, "scene[one]"), (2000, 3000, "scene[two]"))
        else:
            write_scene_spans(channel, (0, 3000, "scene[one]"))
        stages_to_write.append(
            {
                "id": "scenes",
                "executor": "command",
                "command": [
                    "sh",
                    "-c",
                    'printf \'%s\' "$1" > "$REEL_STAGING/scenes.json"',
                    "sh",
                    json.dumps(items),
                ],
                "produces": {"scenes": {"path": "scenes.json"}},
            }
        )
    set_max_retries(channel, retries)
    write_pack(channel, stages_to_write)
    judge = adapter.run
    scene_runs = []
    fail_repairs = True
    # In the partial case, both initial items and the first item repair succeed.
    success_before_failure = 3 if partial else 1

    def make_or_judge(model, prompt, work, log, lock_fd, *, images=()):
        if model == "scene":
            scene_runs.append(model)
            if fail_repairs and len(scene_runs) > success_before_failure:
                return 7
            (work / "scene.md").write_text(f"Scene attempt {len(scene_runs)}.\n")
            return 0
        return judge(model, prompt, work, log, lock_fd, images=images)

    adapter.run = make_or_judge
    adapter.defects = lambda number: (
        [defect(target="scene[one]"), defect(target="scene[two]", location="tile:1:2", excerpt="00:02.000")]
        if partial
        else [defect(target="scene[one]" if foreach else "scene")]
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    failures = min(retries + 1, 11)
    for _ in range(failures):
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
        assert "exited with status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    if media_changed:
        subtitles = channel / "videos/rain/artifacts/extract/evidence/subtitles.srt"
        with subtitles.open("a") as stream:
            stream.write("\n")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    gate = invoke(runner, "gate", "show", "rain", "g3")
    assert ("run_cap" if failures == 11 else "repair_failed") in gate
    assert f"agent runs: {failures + 1 + partial}/12" in gate
    assert ("nothing to approve" in gate) == (partial or media_changed)
    revision = next(
        line.removeprefix("Revision: ") for line in gate.splitlines() if line.startswith("Revision: ")
    )
    calls_before_decision = failures + success_before_failure
    assert len(scene_runs) == calls_before_decision
    assert len(adapter.calls) == 1
    if foreach:
        item = "scene[two]" if partial else "scene[one]"
        blocked = runner.invoke(main, ["tick", "rain", "--retry-item", item])
        assert blocked.exit_code == 1, blocked.output
        assert f"Cannot retry {item}" in blocked.output
        assert "Reject the gate, then run reel tick again." in blocked.output
        assert len(scene_runs) == calls_before_decision
    acceptance = ["approve", "rain", "g3", revision, "--accept-defects", "--reason", "Checked manually."]
    if partial or media_changed:
        denied = runner.invoke(main, acceptance)
        assert denied.exit_code == 1, denied.output
        assert (
            "promoted video repair has no successful review" if partial else "no longer matches"
        ) in denied.output
    if reject:
        invoke(runner, "reject", "rain", "g3", revision, "--note", "Try the scene again.")
        fail_repairs = False
        adapter.defects = lambda number: []
        assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
        assert len(scene_runs) == calls_before_decision + 1
        assert len(adapter.calls) == 2
        assert "Cross-review: clear" in invoke(runner, "gate", "show", "rain", "g3")
    else:
        denied = runner.invoke(main, acceptance[:4])
        assert denied.exit_code == 1, denied.output
        assert "--accept-defects" in denied.output
        invoke(runner, *acceptance)
        assert "Video 'rain' is complete" in invoke(runner, "tick", "rain")
        assert len(scene_runs) == calls_before_decision
        assert len(adapter.calls) == 1


@pytest.mark.parametrize("changed", ["location", "target", "same", "frame-alias"])
def test_video_acceptance_applies_only_to_the_accepted_anchor_and_target(
    tmp_path, channel, video_review, changed
):
    stages, adapter = video_review
    reviewer, maker, _ = stages
    reviewer["rubric"]["targets"] = ["final", "prep"]
    maker["needs"] = ["prep"]
    prep = {
        "id": "prep",
        "executor": "command",
        "command": ["sh", "-c", 'echo prep > "$REEL_STAGING/prep.md"'],
        "produces": {"prep": {"path": "prep.md"}},
    }
    write_pack(channel, [*stages, prep])
    narration = channel / "packs/demo/narration.json"
    narration.write_text(
        '[{"start_ms":0,"end_ms":1000,"text":"Rain."},{"start_ms":1000,"end_ms":2000,"text":"Rain."}]\n'
    )
    accepted = defect() if changed == "frame-alias" else defect(location="narration:0-1000", excerpt="Rain.")
    adapter.defects = lambda number: [accepted]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    revision = next(
        line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
    )
    invoke(runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Anchor checked.")

    candidate = (
        defect(location="time:00:00.000")
        if changed == "frame-alias"
        else defect(
            location="narration:1000-2000" if changed == "location" else "narration:0-1000",
            excerpt="Rain.",
            target="prep" if changed == "target" else "final",
        )
    )
    adapter.defects = lambda number: [candidate]
    evidence = channel / "videos/rain/artifacts/extract/evidence/subtitles.srt"
    with evidence.open("a") as stream:
        stream.write("\n")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    if changed in {"same", "frame-alias"}:
        assert "Cross-review: clear" in shown
        approve(runner, "g3")
    else:
        assert f"Blocking defect: [major] bad-frame at {candidate['location']}" in shown
        assert f"(target: {candidate['target']})" in shown
        new_revision = next(
            line.removeprefix("Revision: ") for line in shown.splitlines() if line.startswith("Revision: ")
        )
        denied = runner.invoke(main, ["approve", "rain", "g3", new_revision])
        assert denied.exit_code == 1, denied.output
        assert "--accept-defects" in denied.output


@pytest.mark.parametrize("review_file_changed", [False, True])
def test_stale_failed_video_review_does_not_show_previous_review_details(
    tmp_path, channel, video_review, review_file_changed
):
    _, adapter = video_review
    set_max_retries(channel, 0)
    adapter.defects = lambda number: [defect()]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "Blocking defect: [major] bad-frame" in invoke(runner, "gate", "show", "rain", "g3")

    (channel / "packs/demo/review.md").write_text("Check the evidence for distracting frames again.\n")
    adapter.exit_code = 7
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1, failed.output
    assert "retries exhausted" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    assert "reviewer_failed" in invoke(runner, "gate", "show", "rain", "g3")

    artifacts = channel / "videos/rain/artifacts"
    subtitles = artifacts / "extract/evidence/subtitles.srt"
    subtitles.write_text(subtitles.read_text().replace("Rain falls.", "It is raining."))
    if review_file_changed:
        (artifacts / "check-script/review.json").write_text("{}")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "g3 (final): upcoming" in shown
    assert "Cross-review: not reviewed yet" in shown
    assert "Blocking defect:" not in shown
    assert "cannot read the review" not in shown


def test_waiving_a_failed_review_does_not_accept_defects_from_previous_media(tmp_path, channel, video_review):
    _, adapter = video_review
    set_max_retries(channel, 0)
    adapter.defects = lambda number: [defect()]
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    first = invoke(runner, "gate", "show", "rain", "g3")
    assert "Blocking defect: [major] bad-frame" in first

    subtitles = channel / "videos/rain/artifacts/extract/evidence/subtitles.srt"
    with subtitles.open("a") as stream:
        stream.write("\n")
    adapter.exit_code = 7
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    second = invoke(runner, "gate", "show", "rain", "g3")
    assert "reviewer_failed" in second
    assert "Blocking defect:" not in second
    revision = next(
        line.removeprefix("Revision: ") for line in second.splitlines() if line.startswith("Revision: ")
    )
    invoke(runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Reviewer unavailable.")
    waived = invoke(runner, "gate", "show", "rain", "g3")
    assert "Accepted by owner: reviewer_failed (Reviewer unavailable.)" in waived
    assert "bad-frame" not in waived

    # The previous media's review is not part of the new, waived revision.
    video = channel / "videos/rain"
    (video / "artifacts/check-script/review.json").unlink()
    invoke(runner, "handoff", "rain")
    assert json.loads((video / "state.json").read_bytes())["handoff"]["g3_revision"] == revision

    with subtitles.open("a") as stream:
        stream.write("\n")
    adapter.exit_code = 0
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    third = invoke(runner, "gate", "show", "rain", "g3")
    assert "Blocking defect: [major] bad-frame" in third
