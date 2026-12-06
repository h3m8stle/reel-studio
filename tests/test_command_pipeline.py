import json
import os
import signal
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from shutil import copytree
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
from shutil import copytree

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
from shutil import copytree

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


def test_tick_blocks_promotion_when_a_pack_check_rejects_staged_artifact(channel, tmp_path):
    pack = channel / "packs/demo"
    with (pack / "pack.yaml").open("a") as stream:
        stream.write(
            "checks:\n"
            "  script-policy:\n"
            "    artifact: script\n"
            "    command: [sh, policy.sh]\n"
            "    uses: [policy.sh]\n"
        )
    (pack / "policy.sh").write_text('cat "$REEL_ARTIFACT" >&2\nexit 1\n')
    runner = CliRunner()
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "pack demo/script-policy" in result.output
    assert "script" in result.output
    assert "Make a scene about rain." in result.output
    assert not (channel / "videos/rain/artifacts/write").exists()
    status = runner.invoke(main, ["status", "rain"])
    assert "write: failed" in status.output
    assert "script-policy" in status.output


def declare_check(owner, filename, name, artifact, command, *, uses=(), blocking=True):
    manifest = owner / filename
    config = yaml.safe_load(manifest.read_text())
    config.setdefault("checks", {})[name] = {
        "artifact": artifact,
        "command": command,
        "uses": list(uses),
        "blocking": blocking,
    }
    manifest.write_text(yaml.safe_dump(config))


def rerun_stage(video, name="write"):
    # Issue #19 supplies stage invalidation. Seed eligibility while preserving official hashes.
    path = video / "state.json"
    state = json.loads(path.read_text())
    state["stages"][name]["status"] = "pending"
    path.write_text(json.dumps(state))


def test_tick_applies_pack_and_channel_checks_and_preserves_the_previous_stage(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "pack.yaml").write_text(
        """\
pipelines:
  text:
    stages:
      - id: write
        executor: command
        command: [sh, write.sh]
        produces:
          notes:
            path: notes.md
          script:
            path: script.md
      - id: consume
        executor: command
        command: [sh, consume.sh]
        needs: [script]
        produces:
          final:
            path: final.md
"""
    )
    (pack / "write.sh").write_text(
        'cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\necho notes > "$REEL_STAGING/notes.md"\n'
    )
    (pack / "consume.sh").write_text('echo consumed > "$REEL_STAGING/final.md"\nprintf . >> consume-runs\n')
    second = channel / "packs/second"
    copytree(pack, second)
    manifest = second / "pack.yaml"
    manifest.write_text(manifest.read_text().replace("path: script.md", "path: second script.md"))
    writer = second / "write.sh"
    writer.write_text(writer.read_text().replace("script.md", "second script.md"))

    start_video(tmp_path, runner)
    result = runner.invoke(
        main, ["new", "other", "--pipeline", "second.text", "--brief", str(tmp_path / "idea.md")]
    )
    assert result.exit_code == 0, result.output
    for name in ("rain", "other"):
        assert runner.invoke(main, ["tick", name]).exit_code == 0

    declare_check(pack, "pack.yaml", "script-policy", "script", ["sh", "policy.sh"], uses=["policy.sh"])
    declare_check(channel, "channel.yaml", "script-policy", "script", ["sh", "policy.sh"], uses=["policy.sh"])
    (pack / "policy.sh").write_text(
        'printf . >> pack-runs\nif grep -q pack-bad "$REEL_ARTIFACT"; then exit 1; fi\n'
    )
    (channel / "policy.sh").write_text(
        'printf . >> channel-runs\nif grep -q channel-bad "$REEL_ARTIFACT"; then exit 1; fi\n'
    )
    set_max_retries(channel, 5)
    first, other = (channel / "videos" / name for name in ("rain", "other"))
    artifact = first / "artifacts/write/script.md"
    second_artifact = other / "artifacts/write/second script.md"
    old = artifact.read_bytes()
    previous_state = json.loads((first / "state.json").read_text())["stages"]["write"]["artifacts"]

    rerun_stage(first, "write")
    rerun_stage(first, "consume")
    (first / "brief.md").write_text("pack-bad\n")
    for _ in range(2):
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 1
        assert "pack demo/script-policy did not pass" in result.output
        assert artifact.read_bytes() == old
        assert (first / "artifacts/write/notes.md").read_bytes() == b"notes\n"
        assert (
            json.loads((first / "state.json").read_text())["stages"]["write"]["artifacts"] == previous_state
        )
        assert (pack / "consume-runs").read_text() == "."
    assert "cached result" in result.output
    assert (pack / "pack-runs").read_text() == "."
    assert (channel / "channel-runs").read_text() == "."

    (pack / "policy.sh").write_text("printf . >> pack-runs\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert artifact.read_bytes() == b"pack-bad\n"
    assert (pack / "pack-runs").read_text() == ".."
    assert (channel / "channel-runs").read_text() == "."
    assert (pack / "consume-runs").read_text() == ".."

    rerun_stage(first)
    (first / "brief.md").write_text("new content\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert (pack / "pack-runs").read_text() == "..."
    assert (channel / "channel-runs").read_text() == ".."

    rerun_stage(other)
    (other / "brief.md").write_text("channel-bad\n")
    result = runner.invoke(main, ["tick", "other"])
    assert result.exit_code == 1
    assert "channel/script-policy did not pass" in result.output
    assert "pack demo" not in result.output
    assert second_artifact.read_bytes() == old
    (channel / "policy.sh").write_text("printf . >> channel-runs\n")
    result = runner.invoke(main, ["tick", "other"])
    assert result.exit_code == 0, result.output
    assert second_artifact.read_bytes() == b"channel-bad\n"
    assert not (second / "pack-runs").exists()
    assert (channel / "channel-runs").read_text() == "...."


def test_check_validates_all_packs_without_running_checks(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    second = channel / "packs/second"
    copytree(pack, second)
    declare_check(channel, "channel.yaml", "future", "voice", ["touch", "ran"])
    result = runner.invoke(main, ["check"])
    assert result.exit_code == 0, result.output
    assert "Warning: Check channel/future" in result.output
    assert not (channel / "ran").exists()

    declare_check(second, "pack.yaml", "broken", "voice", ["true"])
    result = runner.invoke(main, ["check"])
    assert result.exit_code == 1
    assert "pack second/broken targets unknown artifact 'voice'" in result.output
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output

    declare_check(pack, "pack.yaml", "broken", "script", ["true"], uses=["missing"], blocking=False)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert "pack demo/broken uses missing or invalid file 'missing'" in result.output


def test_tick_reports_all_check_failures_but_retries_only_runtime_errors(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    start_video(tmp_path, runner)
    for name, status, blocking in (("rejected", 1, True), ("runtime", 2, True), ("advisory", 1, False)):
        script = f"{name}.sh"
        (pack / script).write_text(f"printf . >> {name}-runs\necho {name}-detail\nexit {status}\n")
        declare_check(pack, "pack.yaml", name, "script", ["sh", script], uses=[script], blocking=blocking)
    for _ in range(2):
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 1
        assert "Warning: Check pack demo/advisory did not pass" in result.stderr
        assert "pack demo/rejected did not pass" in result.output
        assert "pack demo/runtime could not be completed" in result.output
    assert (pack / "rejected-runs").read_text() == "."
    assert (pack / "advisory-runs").read_text() == "."
    assert (pack / "runtime-runs").read_text() == ".."
    status = runner.invoke(main, ["status", "rain"])
    assert "pack demo/runtime could not be completed" in status.output
    assert "runtime-detail" not in status.output


def test_tick_blocks_even_advisory_check_mutation_of_an_unchecked_artifact(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    with manifest.open("a") as stream:
        stream.write("          notes:\n            path: notes.md\n")
    with (pack / "write.sh").open("a") as stream:
        stream.write('echo original > "$REEL_STAGING/notes.md"\n')
    script = 'echo mutated > "$(dirname "$REEL_ARTIFACT")/notes.md"\n'
    (pack / "mutate.sh").write_text(script)
    declare_check(pack, "pack.yaml", "mutation", "script", ["sh", "mutate.sh"], blocking=False)
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "Staged artifacts changed during checks: notes" in result.output
    video = channel / "videos/rain"
    assert not (video / "artifacts/write").exists()
    assert "check_results" not in json.loads((video / "state.json").read_text())


@pytest.mark.parametrize("blocking", [True, False])
def test_tick_discards_the_verdict_when_a_check_dependency_changes(channel, tmp_path, blocking):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "rules.txt").write_text("old")
    (pack / "check.sh").write_text("echo new > rules.txt\n")
    declare_check(
        pack, "pack.yaml", "policy", "script", ["sh", "check.sh"], uses=["rules.txt"], blocking=blocking
    )
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert "Definition of check pack demo/policy changed" in result.output
    assert result.exit_code == (1 if blocking else 0)
    assert "Warning:" in result.stderr if not blocking else "Error:" in result.stderr
    video = channel / "videos/rain"
    assert (video / "artifacts/write").exists() is not blocking
    assert "check_results" not in json.loads((video / "state.json").read_text())
    if not blocking:
        assert (
            "Result discarded. Check definitions will be evaluated when the stage runs again."
            in result.stderr
        )
        assert "Run tick again" not in result.stderr


@pytest.mark.parametrize("interrupt_after", ["backup", "install", "state"])
def test_tick_recovers_a_replacement_before_validating_changed_config(
    channel, tmp_path, monkeypatch, interrupt_after
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    video = channel / "videos/rain"
    artifact = video / "artifacts/write/script.md"
    old = artifact.read_bytes()
    rerun_stage(video)
    (video / "brief.md").write_text("replacement\n")

    rename = Path.rename
    save = VideoState.save

    def rename_then_interrupt(path, target):
        result = rename(path, target)
        if (interrupt_after == "backup" and target.name == "previous") or (
            interrupt_after == "install" and target == artifact.parent
        ):
            raise KeyboardInterrupt
        return result

    def save_then_interrupt(state, path):
        save(state, path)
        if interrupt_after == "state" and state.stages["write"].status == "complete":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", rename_then_interrupt)
        patch.setattr(VideoState, "save", save_then_interrupt)
        result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert "Aborted" in result.output

    config = channel / "channel.yaml"
    original_config = config.read_text()
    config.write_text("max_retries: invalid\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert "Invalid configuration" in result.output
    assert artifact.read_bytes() == (b"replacement\n" if interrupt_after == "state" else old)

    config.write_text(original_config)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    assert artifact.read_bytes() == b"replacement\n"


def test_check_timeout_does_not_leave_a_child_running(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    pack = channel / "packs/demo"
    start_video(tmp_path, runner)
    (pack / "timeout.sh").write_text(
        "sleep 0.8 && echo alive > child-ran &\nprintf . >> timeout-runs\nwait\n"
    )
    declare_check(pack, "pack.yaml", "slow", "script", ["sh", "timeout.sh"])
    monkeypatch.setattr("reel.checks.CHECK_TIMEOUT", 0.2)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "timed out after 0.2 seconds" in result.output
    assert (pack / "timeout-runs").read_text() == "."
    assert "check_results" not in (channel / "videos/rain/state.json").read_text()

    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 1
    assert (pack / "timeout-runs").read_text() == ".."
    sleep(0.8)
    assert not (pack / "child-ran").exists()


def test_check_cache_distinguishes_a_directory_from_a_file_with_the_same_legacy_hash(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    script = pack / "write.sh"
    script.write_text('printf "[]" > "$REEL_STAGING/script.md"\n')
    test_file = pack / "file.sh"
    test_file.write_text('printf . >> file-runs\ntest -f "$REEL_ARTIFACT"\n')
    declare_check(pack, "pack.yaml", "file", "script", ["sh", "file.sh"], uses=["file.sh"])
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output

    video = channel / "videos/rain"
    rerun_stage(video)
    script.write_text('mkdir "$REEL_STAGING/script.md"\n')
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "pack demo/file did not pass" in result.output
    assert (pack / "file-runs").read_text() == ".."
    assert (video / "artifacts/write/script.md").read_text() == "[]"


def test_tick_prunes_removed_check_results_only_when_it_writes_state(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    original = manifest.read_text()
    declare_check(pack, "pack.yaml", "old-policy", "script", ["true"])
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    video = channel / "videos/rain"
    state = video / "state.json"
    previous = state.read_bytes()
    assert b"old-policy" in previous

    manifest.write_text(original)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert state.read_bytes() == previous

    rerun_stage(video)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    assert "check_results" not in json.loads(state.read_text())


def test_tick_stops_before_another_check_can_use_and_restore_mutated_staging(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    start_video(tmp_path, runner)
    for name, script in (
        ("a-change", 'echo good > "$REEL_ARTIFACT"\n'),
        ("b-policy", 'touch ran-policy\ngrep -qx good "$REEL_ARTIFACT"\n'),
        ("c-restore", 'echo "Make a scene about rain." > "$REEL_ARTIFACT"\n'),
    ):
        (pack / f"{name}.sh").write_text(script)
        declare_check(pack, "pack.yaml", name, "script", ["sh", f"{name}.sh"])

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "Staged artifacts changed during checks" in result.output
    assert not (pack / "ran-policy").exists()
    assert not (channel / "videos/rain/artifacts/write").exists()


def test_tick_accepts_declared_artifact_paths_with_case_aliased_parents(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    manifest.write_text(
        manifest.read_text().replace("path: script.md", "path: Nested/script.md")
        + "          notes:\n            path: nested/notes.md\n"
    )
    (pack / "write.sh").write_text(
        'mkdir -p "$REEL_STAGING/Nested" "$REEL_STAGING/nested"\n'
        'echo script > "$REEL_STAGING/Nested/script.md"\n'
        'echo notes > "$REEL_STAGING/nested/notes.md"\n'
    )
    declare_check(pack, "pack.yaml", "policy", "script", ["true"])
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    official = channel / "videos/rain/artifacts/write"
    assert (official / "Nested/script.md").read_text() == "script\n"
    assert (official / "nested/notes.md").read_text() == "notes\n"


def test_tick_terminates_the_check_group_when_the_cli_receives_sigterm(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "slow.sh").write_text(
        """\
if [ ! -f started ]; then
    touch started
    while [ ! -f release ]; do sleep 0.05; done
fi
"""
    )
    declare_check(pack, "pack.yaml", "slow", "script", ["sh", "slow.sh"])
    start_video(tmp_path, runner)

    tick = subprocess.Popen(
        [sys.executable, "-c", "from reel.cli import main; main()", "tick", "rain"],
        cwd=channel,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = monotonic() + 10
        while not (pack / "started").exists() and tick.poll() is None and monotonic() < deadline:
            sleep(0.03)
        assert (pack / "started").exists(), "The checker did not start."
        tick.terminate()
        assert tick.wait(timeout=5) != 0

        # A subprocess killed with the checker may take a short time to close its copy of the lock.
        deadline = monotonic() + 2
        while monotonic() < deadline:
            resumed = runner.invoke(main, ["tick", "rain"])
            if "already running" not in resumed.output:
                break
            sleep(0.03)
        assert resumed.exit_code == 0, resumed.output
    finally:
        (pack / "release").touch()
        if tick.poll() is None:
            tick.kill()
            tick.wait(timeout=5)


def test_tick_reports_a_check_that_replaces_its_artifact_with_a_symlink_loop(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "check.sh").write_text('rm "$REEL_ARTIFACT"\nln -s script.md "$REEL_ARTIFACT"\n')
    declare_check(pack, "pack.yaml", "policy", "script", ["sh", "check.sh"])
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "Staged artifacts changed during checks" in result.output
    status = runner.invoke(main, ["status", "rain"])
    assert "write: failed" in status.output


def test_tick_prunes_an_advisory_check_removed_during_execution(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    (pack / "no-checks.yaml").write_bytes(manifest.read_bytes())
    (pack / "check.sh").write_text(
        'if grep -q remove "$REEL_ARTIFACT"; then cp no-checks.yaml pack.yaml; fi\n'
    )
    declare_check(pack, "pack.yaml", "advisory", "script", ["sh", "check.sh"], blocking=False)
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    video = channel / "videos/rain"
    assert "advisory" in (video / "state.json").read_text()

    rerun_stage(video)
    (video / "brief.md").write_text("remove\n")
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    assert "Warning: Definition of check pack demo/advisory changed" in result.stderr
    assert "check_results" not in json.loads((video / "state.json").read_text())


def test_promoted_artifact_is_isolated_from_stage_writer_with_an_open_handle(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text(
        """\
echo approved > "$REEL_STAGING/script.md"
(
    exec 3>>"$REEL_STAGING/script.md"
    touch writer-open
    while [ ! -f release-writer ]; do sleep 0.02; done
    echo rejected >&3
    touch writer-done
) &
while [ ! -f writer-open ]; do sleep 0.02; done
"""
    )
    (pack / "check.sh").write_text('test "$(cat "$REEL_ARTIFACT")" = approved\n')
    declare_check(pack, "pack.yaml", "policy", "script", ["sh", "check.sh"], uses=["check.sh"])
    start_video(tmp_path, runner)
    try:
        result = runner.invoke(main, ["tick", "rain"])
        assert result.exit_code == 0, result.output
    finally:
        (pack / "release-writer").touch()
    deadline = monotonic() + 5
    while not (pack / "writer-done").exists() and monotonic() < deadline:
        sleep(0.02)
    assert (pack / "writer-done").exists()
    assert (channel / "videos/rain/artifacts/write/script.md").read_bytes() == b"approved\n"


@pytest.mark.parametrize("change", ["path", "mode"])
def test_artifact_path_and_mode_invalidate_the_cached_verdict(channel, tmp_path, change):
    runner = CliRunner()
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    writer = pack / "write.sh"
    writer.write_text('echo data > "$REEL_STAGING/script.md"\nchmod 755 "$REEL_STAGING/script.md"\n')
    (pack / "check.sh").write_text(
        'case "$REEL_ARTIFACT" in *.md) test -x "$REEL_ARTIFACT";; *) exit 1;; esac\n'
    )
    declare_check(pack, "pack.yaml", "policy", "script", ["sh", "check.sh"], uses=["check.sh"])
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    video = channel / "videos/rain"
    rerun_stage(video)

    if change == "path":
        manifest.write_text(manifest.read_text().replace("script.md", "script.txt"))
        writer.write_text(writer.read_text().replace("script.md", "script.txt"))
    else:
        writer.write_text(writer.read_text().replace("755", "644"))
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "pack demo/policy did not pass" in result.output
    assert (video / "artifacts/write/script.md").stat().st_mode & 0o777 == 0o755


def test_tick_cleans_up_a_previous_official_artifact_with_read_only_directories(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text(
        'mkdir -p "$REEL_STAGING/script.md/assets"\n'
        'cat "$REEL_BRIEF" > "$REEL_STAGING/script.md/assets/entry"\n'
        'chmod 555 "$REEL_STAGING/script.md/assets"\n'
    )
    start_video(tmp_path, runner)
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    video = channel / "videos/rain"
    rerun_stage(video)
    (video / "brief.md").write_text("replacement\n")
    result = runner.invoke(main, ["tick", "rain"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    assert (video / "artifacts/write/script.md/assets/entry").read_bytes() == b"replacement\n"
    assert (video / "artifacts/write/script.md/assets").stat().st_mode & 0o777 == 0o555
    assert not (video / ".staging/promotion-write").exists()


@pytest.mark.parametrize("owner", ["stage", "check"])
def test_check_rejects_control_characters_in_uses_paths(channel, owner):
    runner = CliRunner()
    pack = channel / "packs/demo"
    filename = "script\twith-tab.sh"
    (pack / filename).touch()
    if owner == "stage":
        manifest = pack / "pack.yaml"
        config = yaml.safe_load(manifest.read_text())
        config["pipelines"]["text"]["stages"][0]["uses"].append(filename)
        manifest.write_text(yaml.safe_dump(config))
    else:
        declare_check(pack, "pack.yaml", "policy", "script", ["true"], uses=[filename])

    result = runner.invoke(main, ["check"])

    assert result.exit_code == 1
    assert "Expected a relative path" in result.output


def test_tick_blocks_a_check_that_adds_an_undeclared_file(channel, tmp_path):
    runner = CliRunner()
    pack = channel / "packs/demo"
    (pack / "check.sh").write_text('touch "$(dirname "$REEL_ARTIFACT")/extra"\n')
    declare_check(pack, "pack.yaml", "policy", "script", ["sh", "check.sh"])
    start_video(tmp_path, runner)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1
    assert "Staged artifacts changed during checks: unexpected extra." in result.output
    assert not (channel / "videos/rain/artifacts/write").exists()


@pytest.mark.parametrize("blocking", [True, False])
def test_tick_reports_when_a_check_command_cannot_start(channel, tmp_path, blocking):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
    official = video / "artifacts/write/script.md"
    previous = official.read_bytes()
    rerun_stage(video)
    (video / "brief.md").write_text("replacement\n")
    command = str(tmp_path / "missing-check-binary")
    declare_check(channel, "channel.yaml", "policy", "script", [command], blocking=blocking)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == (1 if blocking else 0)
    assert "Check channel/policy could not be completed for artifact 'script'" in result.stderr
    assert "could not run command" in result.stderr
    assert "check_results" not in json.loads((video / "state.json").read_text())
    assert official.read_bytes() == (previous if blocking else b"replacement\n")


def test_tick_recovers_a_first_promotion_from_legacy_state_without_a_journal(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    path = video / "state.json"
    state = json.loads(path.read_text())
    state["stages"]["write"]["status"] = "running"
    path.write_text(json.dumps(state))
    official = video / "artifacts/write"
    official.mkdir(parents=True)
    (official / "incomplete").write_text("not committed\n")
    (channel / "packs/demo/write.sh").write_text(
        'test ! -e "../../videos/rain/artifacts/write" || exit 1\n'
        'echo recovered > "$REEL_STAGING/script.md"\n'
    )

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    assert (official / "script.md").read_bytes() == b"recovered\n"
    assert not (official / "incomplete").exists()
    assert "write: complete" in runner.invoke(main, ["status", "rain"]).output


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
    if caller == "stage":
        (pack / "write.sh").write_text(f'"{sys.executable}" call.py\n')
    else:
        declare_check(pack, "pack.yaml", "caller", "script", [sys.executable, "call.py"])

    result = runner.invoke(main, ["tick", "other"])
    assert result.exit_code == 1
    assert f"Cannot {action} a gate from inside a Reel stage." in result.output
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


def test_tick_stops_if_an_approved_artifact_changed(channel, tmp_path):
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

    script.write_text("An edit after a downstream stage.\n")
    blocked = runner.invoke(main, ["tick", "rain"])
    assert blocked.exit_code == 1
    assert "A later stage has already run." in blocked.output
    assert (artifacts / "finish/final.md").is_file()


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


def test_restoring_approved_artifact_after_failed_repair_recovers_video(channel, tmp_path):
    add_pipeline_gates(channel)
    set_max_retries(channel, 0)
    runner = CliRunner()
    start_video(tmp_path, runner)
    for gate in ("script-review", "final-review"):
        assert runner.invoke(main, ["tick", "rain"]).exit_code == 0
        assert runner.invoke(main, ["approve", "rain", gate, shown_revision(runner)]).exit_code == 0
    script = channel / "videos/rain/artifacts/write/script.md"
    original = script.read_bytes()
    script.unlink()
    (channel / "packs/demo/write.sh").write_text("exit 1\n")
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code == 1
    assert "retries exhausted" in failed.output

    script.write_bytes(original)
    restored = runner.invoke(main, ["tick", "rain"])
    assert restored.exit_code == 0, restored.output
    assert "is complete" in restored.output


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
