import json
import subprocess
import sys
from pathlib import Path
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

from reel.cli import main
from reel.gates import GateState, review_gate
from reel.pipeline import Artifact, CommandStage


def add_pipeline_gates(channel):
    path = channel / "packs/demo/pack.yaml"
    manifest = yaml.safe_load(path.read_text())
    stages = manifest["pipelines"]["text"]["stages"]
    stages[0]["gate"] = "script-review"
    stages.append(
        {
            "id": "finish",
            "gate": "final-review",
            "executor": "command",
            "command": ["sh", "finish.sh"],
            "needs": ["script"],
            "produces": {"final": {"path": "final.md"}},
        }
    )
    path.write_text(yaml.safe_dump(manifest))
    (path.parent / "finish.sh").write_text('printf "Finished\\n" > "$REEL_STAGING/final.md"\n')


def shown_revision(runner, gate=None):
    args = ["gate", "show", "rain"]
    if gate:
        args.append(gate)
    result = runner.invoke(main, args)
    assert result.exit_code == 0, result.output
    return next(
        line.removeprefix("Revision: ")
        for line in result.output.splitlines()
        if line.startswith("Revision: ")
    )


def test_tick_pauses_at_each_pipeline_gate(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    artifacts = channel / "videos/rain/artifacts"

    for _ in range(2):
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'script-review'" in result.output
        assert not (artifacts / "finish").exists()

    status = runner.invoke(main, ["status", "rain"])
    assert "script-review (write): waiting" in status.output
    assert "final-review (finish): upcoming" in status.output
    assert "artifacts/write/script.md" in status.output
    revision = shown_revision(runner)
    wrong = runner.invoke(main, ["approve", "rain", "final-review", revision])
    assert wrong.exit_code == 1
    approved = runner.invoke(main, ["approve", "rain", "script-review", revision])
    assert approved.exit_code == 0, approved.output
    assert not (artifacts / "finish").exists()

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'final-review'" in result.output
    assert (artifacts / "finish/final.md").is_file()
    approved = runner.invoke(
        main, ["approve", "rain", "final-review", shown_revision(runner, "final-review")]
    )
    assert approved.exit_code == 0, approved.output
    assert "is complete" in runner.invoke(main, ["tick", "rain"]).output


def test_legacy_fingerprints_and_approved_g2_survive_empty_defaults(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)

    def reel(*args):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        return result.output

    # Recorded via the CLI on main at 9b6a1f72f91d67dd2a5a288a7204792c0ff8aa63.
    revision = "91c9c2925537b81b80316d461d73ce31cf7f47475aedd790f13d0e85926d1c55"
    reel("tick", "rain")
    assert shown_revision(runner) == revision
    reel("approve", "rain", "script-review", revision)
    reel("tick", "rain")
    state_path = channel / "videos/rain/state.json"
    baseline = state_path.read_bytes()
    assert {name: stage["fingerprint"] for name, stage in json.loads(baseline)["stages"].items()} == {
        "write": "ddae80d7371a2b9d8d7efe4782c21ee2eb77f7f8e96bbb44839f719518833a23",
        "finish": "6ccc77e68c2a27288b8f509d66d11b1f4e21026f11fcca6b42f818b3f4783411",
    }

    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    for stage in config["pipelines"]["text"]["stages"]:
        stage["param_defaults"] = {}
    manifest.write_text(yaml.safe_dump(config))
    status = reel("status", "rain")
    assert "script-review (write): approved" in status
    assert "write: complete" in status
    assert "finish: complete" in status
    assert "Waiting for gate 'final-review'" in reel("tick", "rain")
    assert state_path.read_bytes() == baseline


def test_live_downstream_default_only_stales_the_video_that_uses_it(channel, tmp_path):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    finish = config["pipelines"]["text"]["stages"][1]
    finish.update(params=["style"], param_defaults={"style": "plain"}, uses=["finish.sh"])
    manifest.write_text(yaml.safe_dump(config))
    runs = pack / "finish-runs"
    (pack / "finish.sh").write_text(
        'printf . >> finish-runs\nprintf "%s" "$REEL_PARAMS" > "$REEL_STAGING/final.md"\n'
    )
    runner = CliRunner()
    start_video(tmp_path, runner)

    def reel(*args):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        return result.output

    reel("new", "explicit", "--pipeline", "demo.text", "--brief", str(tmp_path / "idea.md"))
    rain = channel / "videos/rain"
    explicit = channel / "videos/explicit"
    (explicit / "video.yaml").write_text("pipeline: demo.text\nparams: {style: plain}\n")
    final_path = "artifacts/finish/final.md"
    for name in ("rain", "explicit"):
        reel("tick", name)
        gate = reel("gate", "show", name, "script-review")
        revision = next(line.split()[1] for line in gate.splitlines() if line.startswith("Revision: "))
        reel("approve", name, "script-review", revision)
        assert "Waiting for gate 'final-review'" in reel("tick", name)
        assert json.loads((channel / "videos" / name / final_path).read_bytes()) == {"style": "plain"}

    explicit_final = (explicit / final_path).read_bytes()
    explicit_state = (explicit / "state.json").read_bytes()
    finish["param_defaults"]["style"] = "emphasis"
    manifest.write_text(yaml.safe_dump(config))

    status = reel("status", "explicit")
    assert "script-review (write): approved" in status
    assert "finish: complete" in status
    assert "Waiting for gate 'final-review'" in reel("tick", "explicit")
    assert (explicit / final_path).read_bytes() == explicit_final
    assert (explicit / "state.json").read_bytes() == explicit_state
    assert runs.read_text() == ".."

    status = reel("status", "rain")
    assert "script-review (write): approved" in status
    assert "write: complete" in status
    assert "finish: stale" in status
    assert "Waiting for gate 'final-review'" in reel("tick", "rain")
    assert json.loads((rain / final_path).read_bytes()) == {"style": "emphasis"}
    assert runs.read_text() == "..."

    (rain / "video.yaml").write_text("pipeline: demo.text\nparams: {style: plain}\n")
    assert "finish: stale" in reel("status", "rain")
    assert "Waiting for gate 'final-review'" in reel("tick", "rain")
    assert "script-review (write): approved" in reel("status", "rain")
    assert json.loads((rain / final_path).read_bytes()) == {"style": "plain"}


def test_switch_requires_an_explicit_gate_after_rejecting_a_prior_approval(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    (channel / "videos/rain/artifacts/write/script.md").write_text("Pending change.\n")
    rejected = runner.invoke(
        main, ["reject", "rain", "script-review", shown_revision(runner), "--note", "Revisit the edit."]
    )
    assert rejected.exit_code == 0, rejected.output

    revision = approve_positioning(channel, runner, replacement_positioning(channel))
    switched = runner.invoke(main, ["g1", "switch", "rain", revision])
    assert switched.exit_code == 1, switched.output
    assert "Choose an affected gate with --return-to" in switched.output


def test_interrupted_switch_does_not_commit_the_pin_or_reopen_the_gate(channel, tmp_path, monkeypatch):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code == 0, tick.output
    approved_revision = shown_revision(runner, "script-review")
    approved = runner.invoke(main, ["approve", "rain", "script-review", approved_revision])
    assert approved.exit_code == 0, approved.output
    revision = approve_positioning(channel, runner, replacement_positioning(channel))
    state = channel / "videos/rain/state.json"
    before = state.read_bytes()
    replace = Path.replace

    def interrupt(path, target):
        if target == state:
            raise KeyboardInterrupt
        return replace(path, target)

    command = ["g1", "switch", "rain", revision, "--return-to", "script-review"]
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        failed = runner.invoke(main, command)
        assert failed.exit_code == 1, failed.output
        assert "Aborted!" in failed.output
    assert state.read_bytes() == before
    assert shown_revision(runner, "script-review") == approved_revision

    switched = runner.invoke(main, command)
    assert switched.exit_code == 0, switched.output
    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert f"G1 revision: {revision}" in status.output
    assert "script-review (write): waiting" in status.output
    assert shown_revision(runner, "script-review") != approved_revision


def test_approve_rechecks_only_uncached_blocking_checks_for_the_reviewed_outputs(channel, tmp_path):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["pipelines"]["text"]["stages"][0]["produces"]["claims"] = {"path": "claims.md"}
    manifest.write_text(yaml.safe_dump(config))
    with (pack / "write.sh").open("a") as script:
        script.write('printf "verified\\n" > "$REEL_STAGING/claims.md"\n')

    def counted_check(owner, filename, name, artifact, command_body="", *, blocking=True):
        executable = f"{name}.sh"
        (owner / executable).write_text(f"printf . >> {name}.runs\n{command_body}")
        declare_check(
            owner, filename, name, artifact, ["sh", executable], uses=[executable], blocking=blocking
        )

    counted_check(pack, "pack.yaml", "script-policy", "script")
    counted_check(channel, "channel.yaml", "claims-policy", "claims", 'grep -qx verified "$REEL_ARTIFACT"\n')
    counted_check(pack, "pack.yaml", "notes", "claims", blocking=False)
    counted_check(pack, "pack.yaml", "final-policy", "final")

    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert (
        f"claims: {channel / 'videos/rain/artifacts/write/claims.md'}"
        in runner.invoke(main, ["gate", "show", "rain"]).output
    )
    original_revision = shown_revision(runner)
    claims = channel / "videos/rain/artifacts/write/claims.md"
    claims.write_text("unverified\n")
    stale = runner.invoke(main, ["approve", "rain", "script-review", original_revision])
    assert stale.exit_code == 1
    assert "does not match the requested revision" in stale.output
    assert (channel / "claims-policy.runs").read_text() == "."

    approve = ["approve", "rain", "script-review", shown_revision(runner)]
    first = runner.invoke(main, approve)
    assert first.exit_code == 1
    assert "channel/claims-policy did not pass" in first.output
    cached = runner.invoke(main, approve)
    assert "cached result" in cached.output
    assert (channel / "claims-policy.runs").read_text() == ".."
    assert (pack / "script-policy.runs").read_text() == "."
    assert "script-review (write): waiting" in runner.invoke(main, ["status", "rain"]).output

    counted_check(channel, "channel.yaml", "claims-policy", "claims", "exit 2\n")
    for _ in range(2):
        failed = runner.invoke(main, approve)
        assert failed.exit_code == 1
        assert "could not be completed" in failed.output
    assert (channel / "claims-policy.runs").read_text() == "...."

    config = yaml.safe_load((channel / "channel.yaml").read_text())
    del config["checks"]["claims-policy"]
    (channel / "channel.yaml").write_text(yaml.safe_dump(config))
    counted_check(pack, "pack.yaml", "new-policy", "claims")
    counted_check(pack, "pack.yaml", "script-policy", "script", "exit 0\n")
    (pack / "notes.sh").unlink()
    (pack / "final-policy.sh").unlink()
    result = runner.invoke(main, approve)
    assert result.exit_code == 0, result.output
    assert (pack / "new-policy.runs").read_text() == "."
    assert (pack / "script-policy.runs").read_text() == ".."
    assert (pack / "notes.runs").read_text() == "."
    assert (channel / "claims-policy.runs").read_text() == "...."
    assert claims.read_text() == "unverified\n"


def test_approval_only_needs_setup_files_for_current_blocking_checks(channel, tmp_path):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    config["dependencies"] = {}
    config["checks"] = {}
    for name, artifact, blocking in [
        ("required", "script", True),
        ("notes", "script", False),
        ("later", "final", True),
    ]:
        (pack / name).write_text("original")
        config["dependencies"][name] = {"version": "1", "command": ["true"], "uses": [name]}
        config["checks"][name] = {
            "artifact": artifact,
            "blocking": blocking,
            "dependencies": [name],
            "command": ["sh", "-c", f"printf . >> {name}.runs"],
        }
    manifest.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    approve = ["approve", "rain", "script-review", shown_revision(runner)]
    for name in config["dependencies"]:
        (pack / name).unlink()
    failed = runner.invoke(main, approve)
    assert failed.exit_code == 1
    assert "Dependency 'required' uses missing" in failed.output
    (pack / "required").write_text("changed")
    approved = runner.invoke(main, approve)
    assert approved.exit_code == 0, approved.output
    assert (pack / "required.runs").read_text() == ".."
    assert (pack / "notes.runs").read_text() == "."
    assert not (pack / "later.runs").exists()
    assert runner.invoke(main, ["check"]).exit_code == 1


def test_unchanged_gate_approval_runs_no_check_commands(channel, tmp_path):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    for name, blocking in [("required", True), ("advisory", False)]:
        declare_check(
            pack, "pack.yaml", name, "script", ["sh", "-c", f"printf . >> {name}.runs"], blocking=blocking
        )
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0

    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    assert (pack / "required.runs").read_text() == "."
    assert (pack / "advisory.runs").read_text() == "."


@pytest.mark.parametrize("change", ["snapshot", "official", "definition"])
def test_approve_refuses_changes_during_checks(channel, tmp_path, change):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    (pack / "policy.sh").write_text("exit 0\n")
    declare_check(pack, "pack.yaml", "policy", "script", ["sh", "policy.sh"], uses=["policy.sh"])
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    official = channel / "videos/rain/artifacts/write/script.md"
    original_bytes = official.read_bytes()
    mutations = {
        "snapshot": 'echo changed > "$REEL_ARTIFACT"\n',
        "official": "echo changed > ../../videos/rain/artifacts/write/script.md\n",
        "definition": "echo '# changed' >> policy.sh\n",
    }
    (pack / "policy.sh").write_text(mutations[change])
    args = ["approve", "rain", "script-review", shown_revision(runner)]

    failed = runner.invoke(main, args)
    assert failed.exit_code == 1
    assert "changed during" in failed.output
    assert "script-review (write): waiting" in runner.invoke(main, ["status", "rain"]).output
    assert official.read_bytes() == (b"changed\n" if change == "official" else original_bytes)


def test_reject_preserves_note_and_artifacts_until_a_successful_retry(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    pack = channel / "packs/demo"
    script = pack / "write.sh"
    original_command = script.read_text()
    (pack / "policy.sh").write_text('test -s "$REEL_ARTIFACT"\n')
    declare_check(pack, "pack.yaml", "policy", "script", ["sh", "policy.sh"], uses=["policy.sh"])
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    official = channel / "videos/rain/artifacts/write/script.md"
    original_bytes = official.read_bytes()
    revision = shown_revision(runner)
    args = ["reject", "rain", "script-review", revision, "--note"]
    assert runner.invoke(main, [*args, " "]).exit_code == 1
    assert runner.invoke(main, [*args, "Verify the source for the opening claim."]).exit_code == 0

    script.write_text(': > "$REEL_STAGING/script.md"\n')
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "policy did not pass" in failed.output
    assert official.read_bytes() == original_bytes
    status = runner.invoke(main, ["status", "rain"])
    assert "write: failed" in status.output
    assert "Verify the source for the opening claim." in status.output
    assert not (official.parents[1] / "finish").exists()

    script.write_text(original_command)
    assert "Waiting for gate 'script-review'" in runner.invoke(main, ["tick", "rain"]).output
    assert official.read_bytes() == original_bytes
    assert shown_revision(runner) != revision
    assert runner.invoke(main, ["approve", "rain", "script-review", revision]).exit_code == 1
    assert runner.invoke(main, ["reject", "rain", "script-review", revision, "--note", "Old"]).exit_code == 1
    assert "Verify the source" in runner.invoke(main, ["gate", "show", "rain"]).output


@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize("caller", ["stage", "checker"])
def test_stage_process_cannot_decide_a_gate_in_an_idle_video(channel, tmp_path, action, caller):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    revision = shown_revision(runner)
    created = runner.invoke(
        main, ["new", "other", "--pipeline", "demo.text", "--brief", str(tmp_path / "idea.md")]
    )
    assert created.exit_code == 0, created.output
    pack = channel / "packs/demo"
    cli = [
        sys.executable,
        "-c",
        "from reel.cli import main; main()",
        action,
        "rain",
        "script-review",
        revision,
    ]
    if action == "reject":
        cli.extend(["--note", "Do not save this."])
    (pack / "call.py").write_text(
        f"import subprocess\nraise SystemExit(subprocess.run({cli!r}, check=False).returncode)\n"
    )
    original_writer = (pack / "write.sh").read_text()
    if caller == "stage":
        (pack / "write.sh").write_text(f'"{sys.executable}" call.py\n')
    else:
        declare_check(pack, "pack.yaml", "caller", "script", [sys.executable, "call.py"])

    result = runner.invoke(main, ["tick", "other"])
    assert result.exit_code == 1
    assert f"Cannot {action} a gate from inside a Reel stage." in result.output
    if caller == "stage":
        (pack / "write.sh").write_text(original_writer)
    shown = runner.invoke(main, ["gate", "show", "rain"])
    assert "script-review (write): waiting" in shown.output
    assert "Last rejection" not in shown.output
    assert shown_revision(runner) == revision


def test_concurrent_gate_decisions_contend_for_the_video_lock(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    pack = channel / "packs/demo"
    (pack / "wait.py").write_text(
        "from pathlib import Path\n"
        "from time import sleep\n"
        "Path('approving').touch()\n"
        "while not Path('release').exists():\n"
        "    sleep(0.02)\n"
    )
    declare_check(pack, "pack.yaml", "wait", "script", [sys.executable, "wait.py"])
    revision = shown_revision(runner)
    command = [sys.executable, "-c", "from reel.cli import main; main()"]
    with subprocess.Popen(
        [*command, "approve", "rain", "script-review", revision],
        cwd=channel,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as first:
        try:
            deadline = monotonic() + 10
            while not (pack / "approving").exists() and first.poll() is None and monotonic() < deadline:
                sleep(0.02)
            assert (pack / "approving").exists()
            competing = runner.invoke(
                main, ["reject", "rain", "script-review", revision, "--note", "Too late"]
            )
            assert competing.exit_code == 1
            assert "already running" in competing.output

            update = runner.invoke(main, ["pack", "update", "demo", "--force"])
            assert update.exit_code == 1
            assert "Cannot update pack 'demo' while video 'rain' is running." in update.output
        finally:
            (pack / "release").touch()
        output, _ = first.communicate(timeout=10)
        assert first.returncode == 0, output
    assert "script-review (write): approved" in runner.invoke(main, ["status", "rain"]).output


@pytest.mark.parametrize("reproduce", ["same", "different"])
def test_tick_recovers_missing_gated_artifacts_and_keeps_only_matching_approval(channel, tmp_path, reproduce):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    revision = shown_revision(runner)
    assert runner.invoke(main, ["approve", "rain", "script-review", revision]).exit_code == 0
    video = channel / "videos/rain"
    official = video / "artifacts/write/script.md"
    official.unlink()

    for args in [["gate", "show", "rain"], ["status", "rain"]]:
        result = runner.invoke(main, args)
        assert "script-review (write): missing" in result.output
        assert "Missing artifacts: artifacts/write/script.md" in result.output
    assert runner.invoke(main, ["approve", "rain", "script-review", revision]).exit_code == 1
    if reproduce == "different":
        (channel / "packs/demo/write.sh").write_text('echo changed > "$REEL_STAGING/script.md"\n')
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert official.is_file()
    assert (video / "artifacts/finish/final.md").exists() == (reproduce == "same")
    expected_gate = "final-review" if reproduce == "same" else "script-review"
    assert f"Waiting for gate {expected_gate!r}" in resumed.output


def test_gates_keep_matching_approvals_when_their_stages_rerun(channel, tmp_path):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    with (pack / "write.sh").open("a") as stream:
        stream.write("printf . >> write-runs\n")
    runner = CliRunner()
    start_video(tmp_path, runner)
    for gate in ("script-review", "final-review"):
        assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
        assert runner.invoke(main, ["approve", "rain", gate, shown_revision(runner)]).exit_code == 0
    original = shown_revision(runner, "script-review")

    with (pack / "write.sh").open("a") as stream:
        stream.write("# Force a rerun with the same output.\n")
    status = runner.invoke(main, ["status", "rain"])
    assert "write: stale" in status.output
    assert "script-review (write): upcoming" in status.output
    assert "finish: waiting" in status.output
    assert "final-review (finish): upcoming" in status.output
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "is complete" in result.output
    assert (pack / "write-runs").read_text() == ".."
    assert shown_revision(runner, "script-review") == original

    # Regeneration changes the first revision, so the later approval cannot let tick skip it.
    (channel / "videos/rain/brief.md").write_text("Replacement.\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'script-review'" in result.output
    new = shown_revision(runner)
    assert new != original
    assert runner.invoke(main, ["approve", "rain", "script-review", new]).exit_code == 0
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "is complete" in result.output


def test_tick_reopens_an_edited_approval_even_after_a_consumer_ran(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)]).exit_code == 0
    artifacts = channel / "videos/rain/artifacts"
    script = artifacts / "write/script.md"
    script.write_text("An edit before the next tick.\n")
    resumed = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'script-review'" in resumed.output
    assert not (artifacts / "finish").exists()
    assert runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)]).exit_code == 0
    assert "Waiting for gate 'final-review'" in runner.invoke(main, ["tick", "rain"]).output

    old_revision = shown_revision(runner, "script-review")
    script.write_text("An edit after a downstream stage.\n")
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert "Waiting for gate 'script-review'" in resumed.output
    assert (artifacts / "finish/final.md").is_file()
    assert runner.invoke(main, ["approve", "rain", "script-review", old_revision]).exit_code == 1
    approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
    assert approved.exit_code == 0, approved.output
    resumed = runner.invoke(main, ["tick", "rain"])
    assert "Waiting for gate 'final-review'" in resumed.output


def test_missing_ungated_input_hides_dependent_gate_approval_until_regenerated(channel, tmp_path):
    add_pipeline_gates(channel)
    manifest = channel / "packs/demo/pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    del config["pipelines"]["text"]["stages"][0]["gate"]
    manifest.write_text(yaml.safe_dump(config))

    runner = CliRunner()
    start_video(tmp_path, runner)
    assert "Waiting for gate 'final-review'" in runner.invoke(main, ["tick", "rain"]).output
    revision = shown_revision(runner)
    assert runner.invoke(main, ["approve", "rain", "final-review", revision]).exit_code == 0
    (channel / "videos/rain/artifacts/write/script.md").unlink()

    status = runner.invoke(main, ["status", "rain"])
    assert "write: missing" in status.output
    assert "finish: waiting" in status.output
    assert "final-review (finish): upcoming" in status.output
    assert "is complete" in runner.invoke(main, ["tick", "rain"]).output
    assert shown_revision(runner, "final-review") == revision


def test_check_rejects_duplicate_gate_ids_in_one_pipeline(channel):
    add_pipeline_gates(channel)
    manifest = channel / "packs/demo/pack.yaml"
    manifest.write_text(manifest.read_text().replace("final-review", "script-review"))

    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 1
    assert "Duplicate gate 'script-review'" in result.output


def test_tick_does_not_continue_if_an_executor_changes_an_earlier_approved_artifact(channel, tmp_path):
    add_pipeline_gates(channel)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stages = config["pipelines"]["text"]["stages"]
    stages.insert(
        1,
        {
            "id": "middle",
            "executor": "command",
            "command": [sys.executable, "middle.py"],
            "needs": ["script"],
            "produces": {"middle": {"path": "middle.md"}},
        },
    )
    stages[-1]["needs"] = ["middle"]
    manifest.write_text(yaml.safe_dump(config))
    (pack / "middle.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        'Path(json.loads(os.environ["REEL_INPUTS"])["script"]).write_text("changed")\n'
        '(Path(os.environ["REEL_STAGING"]) / "middle.md").write_text("middle")\n'
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)]).exit_code == 0

    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1
    assert "Gate 'script-review' changed during the tick." in blocked.output
    assert not (channel / "videos/rain/artifacts/finish").exists()


@pytest.mark.parametrize("switch_g1", [False, True])
def test_restoring_approved_artifact_after_failed_repair_recovers_video(channel, tmp_path, switch_g1):
    add_pipeline_gates(channel)
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    old_revision = shown_revision(runner)
    assert runner.invoke(main, ["approve", "rain", "script-review", old_revision]).exit_code == 0
    video = channel / "videos/rain"
    script = video / "artifacts/write/script.md"
    original = script.read_bytes()
    script.unlink()
    writer = channel / "packs/demo/write.sh"
    original_writer = writer.read_bytes()
    writer.write_text("exit 1\n")
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "retries exhausted" in failed.output

    script.write_bytes(original)
    if switch_g1:
        replacement = approve_positioning(channel, runner, replacement_positioning(channel))
        switched = runner.invoke(main, ["g1", "switch", "rain", replacement, "--return-to", "script-review"])
        assert switched.exit_code == 0, switched.output
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 1
    writer.write_bytes(original_writer)
    restored = runner.invoke(main, ["tick", "rain"])
    assert restored.exit_code == 0, restored.output
    if switch_g1:
        assert "Waiting for gate 'script-review'" in restored.output
        assert not (video / "artifacts/finish").exists()
        revision = shown_revision(runner)
        assert revision != old_revision
        approved = runner.invoke(main, ["approve", "rain", "script-review", revision])
        assert approved.exit_code == 0, approved.output
        restored = runner.invoke(main, ["tick", "rain"])
        assert restored.exit_code == 0, restored.output
    assert "Waiting for gate 'final-review'" in restored.output


def test_invalid_gate_artifact_keeps_later_recorded_approval_visible(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    for gate in ("script-review", "final-review"):
        assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
        assert runner.invoke(main, ["approve", "rain", gate, shown_revision(runner)]).exit_code == 0
    script = channel / "videos/rain/artifacts/write/script.md"
    script.unlink()
    script.symlink_to(script.name)

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "script-review (write): blocked" in status.output
    assert "final-review (finish): approved" in status.output
    assert "Restore the approved artifacts or start a new video." in status.output
    assert shown_revision(runner, "final-review")
    current = runner.invoke(main, ["gate", "show", "rain"])
    assert current.exit_code == 0, current.output
    assert "must not use a symbolic link" in current.output


def test_status_shows_stage_progress_when_the_pack_is_missing(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    (channel / "packs/demo/pack.yaml").unlink()

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "write: complete" in status.output
    assert "Pack manifest is missing" in status.output


def test_gate_reject_cannot_change_a_video_through_an_external_symlink(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    revision = shown_revision(runner)
    video = channel / "videos/rain"
    external = video.rename(tmp_path / "external")
    previous_state = (external / "state.json").read_bytes()
    video.symlink_to(external, target_is_directory=True)

    result = runner.invoke(main, ["reject", "rain", "script-review", revision, "--note", "Out of channel"])
    assert result.exit_code == 1
    assert "must not use a symbolic link" in result.output
    assert (external / "state.json").read_bytes() == previous_state


@pytest.mark.parametrize("reopen", [False, True])
def test_missing_approved_artifact_blocks_without_rerunning_its_producer(channel, tmp_path, reopen):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)]).exit_code == 0
    assert "Waiting for gate 'final-review'" in runner.invoke(main, ["tick", "rain"]).output
    script = channel / "videos/rain/artifacts/write/script.md"
    original = script.read_bytes()
    script.unlink()
    if reopen:
        revision = approve_positioning(channel, runner, replacement_positioning(channel))
        switched = runner.invoke(main, ["g1", "switch", "rain", revision, "--return-to", "script-review"])
        assert switched.exit_code == 0, switched.output

    for args in [["gate", "show", "rain"], ["status", "rain"]]:
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        assert "script-review (write): blocked" in result.output
        assert "Missing artifacts: artifacts/write/script.md" in result.output
    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1
    assert "Restore the approved artifacts or start a new video." in blocked.output
    assert not script.exists()

    script.write_bytes(original)
    if reopen:
        ready = runner.invoke(main, ["tick", "rain"])
        assert ready.exit_code == 0, ready.output
        assert "Waiting for gate 'script-review'" in ready.output
        approved = runner.invoke(main, ["approve", "rain", "script-review", shown_revision(runner)])
        assert approved.exit_code == 0, approved.output
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'final-review'" in result.output


def test_gate_shows_approval_error_only_for_the_revision_that_failed(channel, tmp_path):
    add_pipeline_gates(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    declare_check(channel, "channel.yaml", "policy", "script", ["false"])
    revision = shown_revision(runner)
    failed = runner.invoke(main, ["approve", "rain", "script-review", revision])
    assert failed.exit_code == 1
    assert (
        "Review issue: Check channel/policy did not pass"
        in runner.invoke(main, ["gate", "show", "rain"]).output
    )

    (channel / "videos/rain/artifacts/write/script.md").write_text("Revised script\n")
    assert shown_revision(runner) != revision
    for args in [["gate", "show", "rain"], ["status", "rain"]]:
        result = runner.invoke(main, args)
        assert "script-review (write): waiting" in result.output
        assert "Review issue:" not in result.output


def test_review_gate_eligibility_depends_on_stage_artifacts_and_prior_approval(tmp_path):
    stage = CommandStage(
        id="write",
        gate="script-review",
        executor="command",
        command=["true"],
        produces={"script": Artifact(path="script.md")},
    )
    record = GateState()

    def review(*, complete=True, reachable=True, downstream_started=False):
        return review_gate(
            tmp_path,
            stage,
            record,
            complete=complete,
            reachable=reachable,
            downstream_started=downstream_started,
        )

    assert review(complete=False).status == "upcoming"
    assert review(reachable=False).status == "upcoming"
    assert review().status == "missing"
    official = tmp_path / "artifacts/write/script.md"
    official.parent.mkdir(parents=True)
    official.write_text("script")
    waiting = review()
    assert waiting.status == "waiting"
    assert waiting.revision is not None
    record.approved_revision = waiting.revision
    assert review().status == "approved"
    assert review(reachable=False).status == "approved"

    official.write_text("revised")
    assert review().status == "waiting"
    assert review().revision != waiting.revision
    assert review(downstream_started=True).status == "waiting"
    official.unlink()
    assert review(downstream_started=True).status == "blocked"
    assert review(complete=False, downstream_started=True).status == "blocked"


def test_same_artifacts_have_a_new_revision_for_a_new_review_round(tmp_path):
    stage = CommandStage(
        id="write",
        gate="script-review",
        executor="command",
        command=["true"],
        produces={"script": Artifact(path="script.md")},
    )
    official = tmp_path / "artifacts/write/script.md"
    official.parent.mkdir(parents=True)
    official.write_text("script")
    first = review_gate(
        tmp_path,
        stage,
        GateState(),
        complete=True,
        reachable=True,
        downstream_started=False,
    )
    second = review_gate(
        tmp_path,
        stage,
        GateState(review_round=1),
        complete=True,
        reachable=True,
        downstream_started=False,
    )
    assert first.revision is not None
    assert second.revision is not None
    assert first.revision != second.revision
