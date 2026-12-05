import json
import os
import signal
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep

import pytest
import yaml
from click.testing import CliRunner

from reel.cli import main
from reel.video import VideoState


def test_init_creates_a_channel_with_its_own_pack_copy(tmp_path):
    channel = tmp_path / "channel"
    runner = CliRunner()

    result = runner.invoke(main, ["init", "--pack", "demo", str(channel)])

    assert result.exit_code == 0, result.output
    assert (channel / ".git").is_dir()
    assert (channel / "channel.md").is_file()
    assert (channel / "channel.yaml").is_file()
    assert (channel / "packs/demo/pack.yaml").is_file()


@pytest.fixture
def channel(tmp_path, monkeypatch):
    root = tmp_path / "channel"
    runner = CliRunner()
    result = runner.invoke(main, ["init", "--pack", "demo", str(root)])
    assert result.exit_code == 0, result.output
    monkeypatch.chdir(root)
    contents = (Path(__file__).resolve().parents[1] / "examples/demo-positioning.yaml").read_bytes()
    (root / "g1/positioning.yaml").write_bytes(contents)
    result = runner.invoke(main, ["g1", "approve", sha256(contents).hexdigest(), "--by", "Demo Owner"])
    assert result.exit_code == 0, result.output
    return root


def set_max_retries(channel, max_retries):
    path = channel / "channel.yaml"
    settings = yaml.safe_load(path.read_text())
    settings["max_retries"] = max_retries
    path.write_text(yaml.safe_dump(settings))


@pytest.mark.parametrize(
    ("path", "contents", "message"),
    [
        ("channel.yaml", "max_retries: -1\n", "max_retries"),
        ("channel.yaml", "max_retries: !!int nope\n", "Invalid configuration"),
        ("channel.yaml", "max_retries: 1\nmax_retries: 2\n", "Duplicate key 'max_retries'"),
        ("packs/demo/pack.yaml", "pipelines: [\n", "pack.yaml"),
        (
            "packs/demo/pack.yaml",
            """\
pipelines:
  text:
    stages:
      - id: first
        executor: command
        command: [echo]
        needs: [second]
        produces: {first: {path: first.md}}
      - id: second
        executor: command
        command: [echo]
        needs: [first]
        produces: {second: {path: second.md}}
""",
            "cycle",
        ),
    ],
)
def test_check_reports_invalid_configuration_and_graph(channel, path, contents, message):
    (channel / path).write_text(contents)

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 1
    assert message in result.output


@pytest.mark.parametrize(
    ("stage_id", "needs", "artifact", "message"),
    [
        ("write", "script", "final", "Duplicate stage 'write'"),
        ("finish", "script", "script", "duplicate or reserved artifact 'script'"),
        ("finish", "script", "brief", "duplicate or reserved artifact 'brief'"),
        ("finish", "unknown", "final", "needs unknown artifact 'unknown'"),
    ],
)
def test_check_rejects_invalid_graph_references(channel, stage_id, needs, artifact, message):
    with (channel / "packs/demo/pack.yaml").open("a") as stream:
        stream.write(
            f"""\
      - id: {stage_id}
        executor: command
        command: [echo]
        needs: [{needs}]
        produces: {{{artifact}: {{path: final.txt}}}}
"""
        )

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 1
    assert message in result.output


@pytest.mark.parametrize("symlink_loop", [False, True])
def test_check_reports_missing_or_invalid_uses_file(channel, symlink_loop):
    used_file = channel / "packs/demo/write.sh"
    used_file.unlink()
    if symlink_loop:
        used_file.symlink_to(used_file.name)

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 1
    assert "uses" in result.output
    assert "write.sh" in result.output


def test_new_records_brief_and_initial_status(channel, tmp_path):
    runner = CliRunner()
    brief = tmp_path / "idea.txt"
    brief.write_text("A scene about rain.\n")

    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    created = runner.invoke(main, ["new", "rain", "--pipeline", "demo.text", "--brief", str(brief)])
    assert created.exit_code == 0, created.output
    assert (channel / "videos/rain/brief.md").read_text() == "A scene about rain.\n"
    assert "demo.text" in (channel / "videos/rain/video.yaml").read_text()
    state = json.loads((channel / "videos/rain/state.json").read_text())
    assert state["schema_version"] == 1

    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "write: pending" in status.output


def test_tick_promotes_the_demo_artifact_and_status_marks_the_stage_complete(channel, tmp_path):
    runner = CliRunner()
    brief = tmp_path / "idea.md"
    brief.write_text("Make a scene about rain.\n")
    created = runner.invoke(main, ["new", "rain", "--pipeline", "demo.text", "--brief", str(brief)])
    assert created.exit_code == 0, created.output

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "Make a scene about rain.\n"
    status = runner.invoke(main, ["status", "rain"])
    assert status.exit_code == 0, status.output
    assert "write: complete" in status.output


@pytest.mark.parametrize(
    ("damaged", "message"),
    [
        ("approval", "Missing or invalid G1 approval"),
        ("active revision", "Invalid active G1 revision"),
        ("snapshot", "G1 snapshot does not match"),
        ("duplicate approval key", "Duplicate key 'revision'"),
        ("snapshot link", "independent file"),
        ("deep approval", "Missing or invalid G1 approval"),
        ("approval timezone", "approved_at must use UTC"),
        ("approval revision", "G1 approval revision does not match"),
    ],
)
def test_new_rejects_damaged_g1_before_creating_a_video(channel, tmp_path, damaged, message):
    active = channel / "g1/active"
    revision = active.read_text().strip()
    approval = channel / f"g1/approvals/{revision}.json"
    snapshot = channel / f"g1/revisions/{revision}.yaml"
    if damaged == "approval":
        approval.unlink()
    elif damaged == "active revision":
        active.write_text("invalid\n")
    elif damaged == "duplicate approval key":
        approval.write_text(approval.read_text().replace("{", f'{{"revision": "{"0" * 64}",', 1))
    elif damaged == "snapshot":
        snapshot.write_text("modified\n")
    elif damaged == "snapshot link":
        snapshot.unlink()
        snapshot.symlink_to(channel / "g1/positioning.yaml")
    elif damaged == "deep approval":
        approval.write_text("[" * 10_000 + "0" + "]" * 10_000)
    else:
        record = json.loads(approval.read_bytes())
        if damaged == "approval timezone":
            record["approved_at"] = "2026-12-05T15:00:00+07:00"
        else:
            record["revision"] = "0" * 64
        approval.write_text(json.dumps(record))
    brief = tmp_path / "brief.md"
    brief.write_text("How rain forms.\n")

    result = CliRunner().invoke(main, ["new", "rain", "--pipeline", "demo.text", "--brief", str(brief)])

    assert result.exit_code == 1
    assert message in result.output
    assert not (channel / "videos").exists()


def test_tick_can_resume_a_video_created_before_g1(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    state_path = channel / "videos/rain/state.json"
    state = json.loads(state_path.read_bytes())
    del state["g1_revision"]
    state_path.write_text(json.dumps(state))
    (channel / "channel.yaml").write_text("max_retries: 2\n")

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    assert "g1_revision" not in json.loads(state_path.read_bytes())


def test_stage_cannot_approve_a_replacement_g1(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    original_settings = (channel / "channel.yaml").read_bytes()
    active = channel / "g1/active"
    original_revision = active.read_bytes()
    draft = channel / "g1/positioning.yaml"
    replacement = draft.read_bytes().replace(b"Clear and curious", b"Calm and curious")
    draft.write_bytes(replacement)
    revision = sha256(replacement).hexdigest()
    (channel / "packs/demo/write.sh").write_text(
        f'"{sys.executable}" -c "from reel.cli import main; main()" g1 approve {revision} --by Stage\n'
    )

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "G1 cannot be approved from inside a Reel stage" in result.output
    assert (channel / "channel.yaml").read_bytes() == original_settings
    assert active.read_bytes() == original_revision


def start_video(tmp_path, runner):
    brief = tmp_path / "idea.md"
    brief.write_text("Make a scene about rain.\n")
    created = runner.invoke(main, ["new", "rain", "--pipeline", "demo.text", "--brief", str(brief)])
    assert created.exit_code == 0, created.output


def test_tick_accepts_artifacts_when_the_videos_directory_is_a_symlink(channel, tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    (channel / "videos").symlink_to(storage, target_is_directory=True)
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    assert (storage / "rain/artifacts/write/script.md").read_text() == "Make a scene about rain.\n"


def test_tick_rejects_symlinks_inside_staging(channel, tmp_path):
    (channel / "packs/demo/write.sh").write_text('ln -s "$REEL_BRIEF" "$REEL_STAGING/script.md"\n')
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "Staged artifact 'script' must not use a symbolic link" in result.output
    assert not (channel / "videos/rain/artifacts/write").exists()


def test_tick_does_not_promote_a_partial_set_of_artifacts(channel, tmp_path):
    manifest = channel / "packs/demo/pack.yaml"
    with manifest.open("a") as stream:
        stream.write("          notes:\n            path: notes.md\n")
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "Missing artifact 'notes'" in result.output
    assert not (channel / "videos/rain/artifacts/write").exists()
    status = runner.invoke(main, ["status", "rain"])
    assert "write: failed" in status.output
    assert "notes.md" in status.output


def test_tick_stops_after_the_configured_retry_limit(channel, tmp_path):
    set_max_retries(channel, 1)
    (channel / "packs/demo/write.sh").write_text(
        """\
printf '.' >> "$REEL_BRIEF.runs"
printf 'do not promote' > "$REEL_STAGING/script.md"
echo 'demo failure' >&2
exit 7
"""
    )
    runner = CliRunner()
    start_video(tmp_path, runner)

    first = runner.invoke(main, ["tick", "rain"])
    second = runner.invoke(main, ["tick", "rain"])
    exhausted = runner.invoke(main, ["tick", "rain"])

    assert first.exit_code == second.exit_code == exhausted.exit_code == 1
    assert "Command exited with status 7: demo failure" in first.output
    assert "retries exhausted" in second.output
    assert "retries exhausted" in exhausted.output
    assert (channel / "videos/rain/brief.md.runs").read_text() == ".."
    assert not (channel / "videos/rain/artifacts/write").exists()


@pytest.mark.parametrize("lower_retry_limit", [False, True])
def test_tick_recovers_after_promotion_before_saving_state(channel, tmp_path, monkeypatch, lower_retry_limit):
    runner = CliRunner()
    start_video(tmp_path, runner)
    script = channel / "packs/demo/write.sh"
    if lower_retry_limit:
        script.write_text("exit 7\n")
        failed = runner.invoke(main, ["tick", "rain"])
        assert failed.exit_code == 1
        assert "Command exited with status 7" in failed.output

    artifact = channel / "videos/rain/artifacts/write/script.md"
    script.write_text('echo "first output" > "$REEL_STAGING/script.md"\n')
    save = VideoState.save

    def interrupt_completion(state, video):
        if state.stages["write"].status == "complete":
            raise KeyboardInterrupt
        save(state, video)

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt_completion)
        interrupted = runner.invoke(main, ["tick", "rain"])
    assert interrupted.exit_code == 1
    assert "Aborted" in interrupted.output
    assert artifact.read_text() == "first output\n"
    assert "write: running" in runner.invoke(main, ["status", "rain"]).output

    script.write_text('echo "replacement output" > "$REEL_STAGING/script.md"\n')
    if lower_retry_limit:
        set_max_retries(channel, 0)

        exhausted = runner.invoke(main, ["tick", "rain"])

        assert exhausted.exit_code == 1
        assert "retries exhausted: The previous attempt was interrupted." in exhausted.output
        assert "write: failed" in runner.invoke(main, ["status", "rain"]).output
        assert not artifact.parent.exists()
        set_max_retries(channel, 1)

    resumed = runner.invoke(main, ["tick", "rain"])

    assert resumed.exit_code == 0, resumed.output
    assert artifact.read_text() == "replacement output\n"
    assert "write: complete" in runner.invoke(main, ["status", "rain"]).output


def test_tick_resumes_an_interrupted_stage_and_keeps_completed_predecessors(channel, tmp_path):
    pack = channel / "packs/demo"
    with (pack / "pack.yaml").open("a") as stream:
        stream.write(
            f"""\
      - id: finish
        executor: command
        command: [{json.dumps(sys.executable)}, finish.py]
        needs: [script]
        uses: [finish.py]
        produces:
          final:
            path: final.txt
"""
        )
    finish = pack / "finish.py"
    finish.write_text(
        """\
import os
import signal
from pathlib import Path

marker = Path("interrupted")
if not marker.exists():
    marker.touch()
    Path(os.environ["REEL_STAGING"], "final.txt").write_text("discard me")
    os.kill(os.getppid(), signal.SIGINT)
"""
    )
    runner = CliRunner()
    start_video(tmp_path, runner)

    interrupted = subprocess.run(
        [sys.executable, "-c", "from reel.cli import main; main()", "tick", "rain"],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        cwd=channel,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert interrupted.returncode == 1
    assert "Aborted" in interrupted.stderr
    before = runner.invoke(main, ["status", "rain"])
    assert "write: complete" in before.output
    assert "finish: running" in before.output
    assert not (channel / "videos/rain/artifacts/finish").exists()

    (pack / "write.sh").write_text("exit 99\n")
    finish.write_text(
        """\
import json
import os
from pathlib import Path

source = Path(json.loads(os.environ["REEL_INPUTS"])["script"])
Path(os.environ["REEL_STAGING"], "final.txt").write_text(source.read_text() + "Done.\\n")
"""
    )

    resumed = runner.invoke(main, ["tick", "rain"])

    assert resumed.exit_code == 0, resumed.output
    final = channel / "videos/rain/artifacts/finish/final.txt"
    assert final.read_text() == "Make a scene about rain.\nDone.\n"
    after = runner.invoke(main, ["status", "rain"])
    assert "finish: complete" in after.output


def test_init_creates_a_git_repo_in_a_dash_prefixed_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(main, ["init", "--pack", "demo", "--", "--bare"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "--bare/.git").is_dir()
    assert not (tmp_path / "HEAD").exists()


def test_tick_waits_for_a_stage_command_to_exit_after_the_cli_is_terminated(channel, tmp_path):
    set_max_retries(channel, 0)
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text(
        """\
if [ ! -f started ]; then
    touch started
    while [ ! -f release ]; do sleep 0.05; done
    exit 0
fi
cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"
"""
    )
    runner = CliRunner()
    start_video(tmp_path, runner)

    tick = subprocess.Popen(
        [sys.executable, "-c", "from reel.cli import main; main()", "tick", "rain"],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        cwd=channel,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = monotonic() + 10
        while not (pack / "started").exists() and tick.poll() is None and monotonic() < deadline:
            sleep(0.03)
        assert (pack / "started").exists(), "The stage command did not start."
        tick.terminate()
        assert tick.wait(timeout=5) == -signal.SIGTERM

        busy = runner.invoke(main, ["tick", "rain"])
        assert busy.exit_code == 1
        assert "already running" in busy.output
        assert "write: running" in runner.invoke(main, ["status", "rain"]).output
    finally:
        (pack / "release").touch()
        if tick.poll() is None:
            tick.kill()
            tick.wait(timeout=5)

    deadline = monotonic() + 5
    resumed = runner.invoke(main, ["tick", "rain"])
    while "already running" in resumed.output and monotonic() < deadline:
        sleep(0.03)
        resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "Make a scene about rain.\n"


def test_finished_stage_releases_video_with_a_background_process(channel, tmp_path):
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text(
        """\
(while [ ! -f release ]; do sleep 0.05; done) &
cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"
"""
    )
    runner = CliRunner()
    start_video(tmp_path, runner)
    try:
        first = subprocess.run(
            [sys.executable, "-c", "from reel.cli import main; main()", "tick", "rain"],
            cwd=channel,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert first.returncode == 0, first.stderr

        second = runner.invoke(main, ["tick", "rain"])

        assert second.exit_code == 0, second.output
        assert "write: complete" in runner.invoke(main, ["status", "rain"]).output
    finally:
        (pack / "release").touch()


def test_check_rejects_a_pack_name_that_the_cli_cannot_select(channel):
    (channel / "packs/demo").rename(channel / "packs/Bad_Pack")

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 1
    assert "Invalid pack name 'Bad_Pack'" in result.output


def test_a_numeric_pack_and_pipeline_name_round_trip(channel, tmp_path):
    pack = channel / "packs/12"
    (channel / "packs/demo").rename(pack)
    manifest = pack / "pack.yaml"
    manifest.write_text(manifest.read_text().replace("  text:", '  "34":'))
    brief = tmp_path / "idea.md"
    brief.write_text("Use a numeric pipeline name.\n")
    runner = CliRunner()

    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    created = runner.invoke(main, ["new", "rain", "--pipeline", "12.34", "--brief", str(brief)])
    assert created.exit_code == 0, created.output
    ticked = runner.invoke(main, ["tick", "rain"])

    assert ticked.exit_code == 0, ticked.output
    script = channel / "videos/rain/artifacts/write/script.md"
    assert script.read_text() == "Use a numeric pipeline name.\n"


def test_check_rejects_output_paths_that_alias_on_macos(channel):
    manifest = channel / "packs/demo/pack.yaml"
    with manifest.open("a") as stream:
        stream.write("          duplicate:\n            path: SCRIPT.MD\n")

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 1
    assert "overlapping artifact paths" in result.output


@pytest.mark.parametrize(
    "commands",
    [
        "command: [false]\n        command: [sh, write.sh]",
        "<<: {command: [false], command: [sh, write.sh]}",
    ],
)
def test_check_rejects_duplicate_manifest_keys(channel, commands):
    manifest = channel / "packs/demo/pack.yaml"
    manifest.write_text(manifest.read_text().replace("command: [sh, write.sh]", commands))

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 1
    assert "Duplicate key 'command'" in result.output


def test_check_accepts_an_explicit_override_of_a_merged_key(channel):
    manifest = channel / "packs/demo/pack.yaml"
    commands = "<<: {command: [false]}\n        command: [sh, write.sh]"
    manifest.write_text(manifest.read_text().replace("command: [sh, write.sh]", commands))

    result = CliRunner().invoke(main, ["check"])

    assert result.exit_code == 0, result.output
