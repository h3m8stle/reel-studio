import json
import sys
from hashlib import sha256

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import declare_check, set_max_retries, start_video

from reel.cli import main


def test_status_and_tick_detect_an_edited_brief(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    video = channel / "videos/rain"
    (video / "brief.md").write_text("A new brief.\n")

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "write: stale" in status.output
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert (video / "artifacts/write/script.md").read_text() == "A new brief.\n"
    assert "write: complete" in runner.invoke(main, ["status", "rain"]).output


@pytest.mark.parametrize("edit", ["uses", "declaration"])
def test_tick_runs_only_stages_affected_by_a_pack_edit(channel, tmp_path, edit):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    short = config["pipelines"].pop("text")
    config["pipelines"] = {"text": short, "long": {"stages": [dict(short["stages"][0])]}}
    stages = config["pipelines"]["long"]["stages"]
    stages[0]["uses"] = ["long.sh"]
    stages[0]["command"] = ["sh", "long.sh"]
    stages.extend(
        [
            {
                "id": "consume",
                "executor": "command",
                "command": ["sh", "-c", 'printf . >> consume-runs; touch "$REEL_STAGING/final"'],
                "needs": ["script"],
                "produces": {"final": {"path": "final"}},
            },
            {
                "id": "independent",
                "executor": "command",
                "command": ["sh", "-c", 'printf . >> independent-runs; touch "$REEL_STAGING/notes"'],
                "produces": {"notes": {"path": "notes"}},
            },
        ]
    )
    manifest.write_text(yaml.safe_dump(config))
    writer = pack / "long.sh"
    writer.write_text('echo original > "$REEL_STAGING/script.md"\nprintf . >> long-runs\n')

    runner = CliRunner()
    start_video(tmp_path, runner)
    added = runner.invoke(
        main, ["new", "long", "--pipeline", "demo.long", "--brief", str(tmp_path / "idea.md")]
    )
    assert added.exit_code == 0, added.output
    for video in ("rain", "long"):
        result = runner.invoke(main, ["tick", video])
        assert result.exit_code == 0, result.output

    # The first rerun preserves the writer's artifact hash.
    if edit == "uses":
        with writer.open("a") as stream:
            stream.write("# A source edit with identical output\n")
    else:
        stages[0]["command"].append("unused-argument")
        manifest.write_text(yaml.safe_dump(config))
    assert "write: complete" in runner.invoke(main, ["status", "rain"]).output
    assert "write: stale" in runner.invoke(main, ["status", "long"]).output
    result = runner.invoke(main, ["tick", "long"])
    assert result.exit_code == 0, result.output
    assert (pack / "long-runs").read_text() == ".."
    assert (pack / "consume-runs").read_text() == "."

    # A different artifact hash invalidates its consumer, while the other branch stays complete.
    writer.write_text(writer.read_text().replace("echo original", "echo updated"))
    result = runner.invoke(main, ["tick", "long"])
    assert result.exit_code == 0, result.output
    assert (pack / "long-runs").read_text() == "..."
    assert (pack / "consume-runs").read_text() == ".."
    assert (pack / "independent-runs").read_text() == "."


def test_stage_receives_and_tracks_only_its_declared_video_params(channel, tmp_path):
    pack = channel / "packs/demo"
    (pack / "params.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        'Path(os.environ["REEL_STAGING"], sys.argv[1]).write_text(os.environ["REEL_PARAMS"])\n'
        'with Path(sys.argv[1] + "-runs").open("a") as log:\n'
        '    log.write(".")\n'
    )
    stages = [
        {
            "id": stage,
            "executor": "command",
            "command": [sys.executable, "params.py", stage],
            "params": [key],
            "uses": ["params.py"],
            "produces": {stage: {"path": stage}},
        }
        for stage, key in (("first", "size"), ("second", "captions"))
    ]
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"text": {"stages": stages}}}))
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    settings = video / "video.yaml"
    missing = runner.invoke(main, ["tick", "rain"])
    assert missing.exit_code == 1
    assert "Stage 'first' is missing video parameters: size." in missing.output
    assert not (pack / "first-runs").exists()

    settings.write_text("pipeline: demo.text\nparams: {size: 9, captions: true, unused: note}\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert json.loads((video / "artifacts/first/first").read_text()) == {"size": 9}
    assert json.loads((video / "artifacts/second/second").read_text()) == {"captions": True}

    settings.write_text("pipeline: demo.text\nparams: {unused: changed, captions: true, size: 16}\n")
    status = runner.invoke(main, ["status", "rain"])
    assert "first: stale" in status.output
    assert "second: complete" in status.output
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert json.loads((video / "artifacts/first/first").read_text()) == {"size": 16}
    assert (pack / "first-runs").read_text() == ".."
    assert (pack / "second-runs").read_text() == "."


def test_stage_defaults_yield_to_explicit_falsy_values(channel, tmp_path):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stage = config["pipelines"]["text"]["stages"][0]
    stage.update(
        command=["sh", "-c", 'printf "%s" "$REEL_PARAMS" > "$REEL_STAGING/script.md"'],
        params=["size", "captions", "label", "optional", "source"],
        param_defaults={"size": 9, "captions": True, "label": "draft", "optional": None},
    )
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    output = video / "artifacts/write/script.md"
    settings = video / "video.yaml"
    settings.write_text('pipeline: demo.text\nparams: {label: ""}\n')
    missing = runner.invoke(main, ["tick", "rain"])
    assert missing.exit_code == 1, missing.output
    assert "Stage 'write' is missing video parameters: source." in missing.output
    assert not output.exists()

    settings.write_text("pipeline: demo.text\nparams: {source: script}\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_bytes()) == {
        "size": 9,
        "captions": True,
        "label": "draft",
        "optional": None,
        "source": "script",
    }
    settings.write_text(
        "pipeline: demo.text\n"
        "params: {size: 9, captions: true, label: draft, optional: null, source: script}\n"
    )
    assert "write: complete" in runner.invoke(main, ["status", "rain"]).output

    settings.write_text(
        'pipeline: demo.text\nparams: {size: 0, captions: false, label: "", source: script}\n'
    )
    assert "write: stale" in runner.invoke(main, ["status", "rain"]).output
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_bytes()) == {
        "size": 0,
        "captions": False,
        "label": "",
        "optional": None,
        "source": "script",
    }

    settings.write_text("pipeline: demo.text\nparams: {label: null, source: script}\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_bytes()) == {
        "size": 9,
        "captions": True,
        "label": None,
        "optional": None,
        "source": "script",
    }


@pytest.mark.parametrize(
    ("defaults", "message"),
    [
        ("{typo: 1}", "not declared in params: typo"),
        ("{'bad name': 1}", "String should match pattern"),
        ("{size: [1]}", "Input should be a valid number"),
        ("{size: .inf}", "Input should be a finite number"),
        ("null", "Input should be a valid dictionary"),
        ("{size: 1, size: 2}", "Duplicate key 'size'"),
    ],
)
def test_check_rejects_invalid_stage_defaults(channel, defaults, message):
    manifest = channel / "packs/demo/pack.yaml"
    contents = manifest.read_text().replace(
        "        executor: command\n",
        f"        executor: command\n        params: [size]\n        param_defaults: {defaults}\n",
    )
    manifest.write_text(contents)
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1, result.output
    assert message in result.output


def test_tick_detects_a_brief_changed_during_execution(channel, tmp_path):
    writer = channel / "packs/demo/write.sh"
    writer.write_text(
        'cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n'
        "if [ ! -e edited ]; then\n"
        "  touch edited\n"
        '  echo "Changed while running." > "$REEL_BRIEF"\n'
        "fi\n"
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    output = video / "artifacts/write/script.md"
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    assert output.read_text() == "Make a scene about rain.\n"
    assert "write: stale" in runner.invoke(main, ["status", "rain"]).output
    second = runner.invoke(main, ["tick", "rain"])
    assert second.exit_code == 0, second.output
    assert output.read_text() == "Changed while running.\n"


def test_stage_without_a_recorded_fingerprint_runs_once(channel, tmp_path):
    pack = channel / "packs/demo"
    with (pack / "write.sh").open("a") as stream:
        stream.write("printf . >> write-runs\n")
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    state_path = channel / "videos/rain/state.json"
    state = json.loads(state_path.read_bytes())
    del state["stages"]["write"]["fingerprint"]
    state_path.write_text(json.dumps(state))
    saved = state_path.read_bytes()

    status = runner.invoke(main, ["status", "rain"])
    assert "write: stale" in status.output
    assert "No recorded fingerprint." in status.output
    assert state_path.read_bytes() == saved
    for _ in range(2):
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 0, result.output
    assert (pack / "write-runs").read_text() == ".."


def test_check_and_channel_identity_changes_do_not_make_a_stage_stale(channel, tmp_path):
    pack = channel / "packs/demo"
    with (pack / "write.sh").open("a") as stream:
        stream.write("printf . >> write-runs\n")
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    declare_check(pack, "pack.yaml", "new-policy", "script", ["false"])
    draft = channel / "g1/positioning.yaml"
    edited = draft.read_bytes() + b"\n# A different approved revision\n"
    draft.write_bytes(edited)
    approved = runner.invoke(main, ["g1", "approve", sha256(edited).hexdigest(), "--by", "Owner"])
    assert approved.exit_code == 0, approved.output

    assert "write: complete" in runner.invoke(main, ["status", "rain"]).output
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert (pack / "write-runs").read_text() == "."


def test_failed_stale_rerun_preserves_the_official_artifact(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    official = channel / "videos/rain/artifacts/write/script.md"
    previous = official.read_text()
    pack = channel / "packs/demo"
    declare_check(pack, "pack.yaml", "policy", "script", ["false"])
    (channel / "videos/rain/brief.md").write_text("Replacement.\n")

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert "policy did not pass" in result.output
    assert official.read_text() == previous
    declare_check(pack, "pack.yaml", "policy", "script", ["true"])
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert official.read_text() == "Replacement.\n"


def test_consumer_reruns_when_a_nested_artifact_changes_type(channel, tmp_path):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stages = config["pipelines"]["text"]["stages"]
    stages.append(
        {
            "id": "consume",
            "executor": "command",
            "command": [sys.executable, "consume.py"],
            "needs": ["script"],
            "produces": {"final": {"path": "final"}},
        }
    )
    manifest.write_text(yaml.safe_dump(config))
    (pack / "consume.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        'child = Path(json.loads(os.environ["REEL_INPUTS"])["script"], "manifest")\n'
        'Path(os.environ["REEL_STAGING"], "final").write_text(str(child.is_dir()))\n'
    )
    writer = pack / "write.sh"
    writer.write_text('mkdir -p "$REEL_STAGING/script.md/manifest"\n')
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    final = channel / "videos/rain/artifacts/consume/final"
    assert final.read_text() == "True"

    writer.write_text('mkdir "$REEL_STAGING/script.md"\nprintf "[]" > "$REEL_STAGING/script.md/manifest"\n')
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert final.read_text() == "False"


@pytest.mark.parametrize("completed_before_failure", [False, True])
def test_changed_fingerprint_allows_a_new_attempt_after_retries_are_exhausted(
    channel, tmp_path, completed_before_failure
):
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    if completed_before_failure:
        original = runner.invoke(main, ["tick", "rain"])
        assert original.exit_code == 0, original.output
    brief = channel / "videos/rain/brief.md"
    writer = channel / "packs/demo/write.sh"
    writer.write_text(
        'grep -qx "Corrected." "$REEL_BRIEF" && cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n'
    )

    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "exited with status 1" in failed.output
    exhausted = runner.invoke(main, ["tick", "rain"])
    assert exhausted.exit_code == 1
    assert "Stage 'write' retries exhausted:" in exhausted.output

    brief.write_text("Corrected.\n")
    repaired = runner.invoke(main, ["tick", "rain"])
    assert repaired.exit_code == 0, repaired.output
    official = channel / "videos/rain/artifacts/write/script.md"
    assert official.read_text() == "Corrected.\n"
