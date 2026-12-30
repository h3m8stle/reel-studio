import json
import os
import signal
import subprocess
import sys
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import sha256
from pathlib import Path
from shlex import quote
from shutil import copytree
from time import monotonic, sleep

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import declare_check, set_max_retries, start_video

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
    # Vary the command outcome while keeping the stage fingerprint unchanged.
    (channel / "packs/demo/write.sh").write_text(
        '[ -n "${REEL_TEST_OUTPUT:-}" ] || exit 7\n'
        'printf "%s\\n" "$REEL_TEST_OUTPUT" > "$REEL_STAGING/script.md"\n'
    )
    if lower_retry_limit:
        failed = runner.invoke(main, ["tick", "rain"], env={"REEL_TEST_OUTPUT": None})
        assert failed.exit_code == 1
        assert "Command exited with status 7" in failed.output

    artifact = channel / "videos/rain/artifacts/write/script.md"
    save = VideoState.save

    def interrupt_completion(state, video):
        if state.stages["write"].status == "complete":
            raise KeyboardInterrupt
        save(state, video)

    with monkeypatch.context() as patch:
        patch.setattr(VideoState, "save", interrupt_completion)
        interrupted = runner.invoke(main, ["tick", "rain"], env={"REEL_TEST_OUTPUT": "first output"})
    assert interrupted.exit_code == 1
    assert "Aborted" in interrupted.output
    assert artifact.read_text() == "first output\n"
    assert "write: running" in runner.invoke(main, ["status", "rain"]).output

    if lower_retry_limit:
        set_max_retries(channel, 0)

        exhausted = runner.invoke(main, ["tick", "rain"])

        assert exhausted.exit_code == 1
        assert "retries exhausted: The previous attempt was interrupted." in exhausted.output
        assert "write: failed" in runner.invoke(main, ["status", "rain"]).output
        assert not artifact.parent.exists()
        set_max_retries(channel, 1)

    resumed = runner.invoke(main, ["tick", "rain"], env={"REEL_TEST_OUTPUT": "replacement output"})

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
    with (pack / "write.sh").open("a") as stream:
        stream.write("printf . >> write-runs\n")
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
    assert (pack / "write-runs").read_text() == "."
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


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGKILL])
def test_tick_waits_for_a_stage_command_to_exit_after_the_cli_is_terminated(channel, tmp_path, stop_signal):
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
        tick.send_signal(stop_signal)
        assert tick.wait(timeout=5) == -stop_signal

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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux cleanup without close_range")
@pytest.mark.parametrize("isolation", ["missing", "denied"])
@pytest.mark.parametrize("legacy", [False, True])
def test_command_timeout_without_close_range(channel, tmp_path, monkeypatch, isolation, legacy):
    from struct import pack_into

    from reel import stage_environment

    attempted = []

    def statx(fd, path, flags, mask, result):
        attempted.append("statx")
        # Plausible mount evidence must not make an in-process probe acceptable.
        with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
            mount = next(int(line.split()[1]) for line in info if line.startswith(b"mnt_id:"))
        pack_into("=I140xQ", result, 0, 0x1000, mount)
        return 0

    def syscall(*args):
        attempted.append("openat2")
        return -1

    libc = stage_environment.CDLL(None)
    close_range = None if isolation == "missing" else lambda *args: -1
    monkeypatch.setattr(libc, "close_range", close_range, raising=False)
    monkeypatch.setattr(libc, "statx", None if legacy else statx, raising=False)
    monkeypatch.setattr(libc, "syscall", syscall)
    monkeypatch.setattr(stage_environment, "CDLL", lambda name: libc)
    check_command_timeout(channel, tmp_path, monkeypatch, uncertain=True)
    assert attempted == []


def install_legacy_lookup(stage_environment, case, marker):
    # Only in the disposable observer. Model the syscall policy without
    # changing any mounts or invoking the host's openat2 implementation.
    import os
    import sys
    from pathlib import Path

    libc = stage_environment.CDLL(None)
    libc.statx = (lambda *args: 0) if case == "no-mask" else None

    def lookup(number, root, path, how, size):
        if number != 437 or b"/fdinfo/" not in path:
            raise AssertionError("unexpected lookup")
        Path(marker).touch()
        if case == "fatal":
            os._exit(1)
        if case == "stalled":
            from time import sleep

            sleep(6)
            return -1
        if case == "foreign":
            return os.open(Path(marker).parent, os.O_RDONLY | os.O_DIRECTORY)
        if case == "unavailable":
            return -1
        if case == "same-device" and int.from_bytes(how[16:24], sys.byteorder) & 1:
            return -1
        return os.open(path, os.O_RDONLY, dir_fd=root)

    libc.syscall = lookup
    stage_environment.CDLL = lambda name: libc


@pytest.mark.usefixtures("private_fd_table")
@pytest.mark.skipif(sys.platform != "linux", reason="Linux isolated mount evidence")
@pytest.mark.parametrize(
    "case", ["fdinfo", "no-mask", "unavailable", "fatal", "foreign", "stalled", "same-device"]
)
def test_command_timeout_with_isolated_legacy_lookup(channel, tmp_path, monkeypatch, case):
    from inspect import getsource

    from reel import stage_environment

    marker = tmp_path / "lookup"
    setup = getsource(install_legacy_lookup)
    setup += f"\ninstall_legacy_lookup(stage_environment, {case!r}, {str(marker)!r})\n"
    anchor = "from reel import stage_environment\n"
    worker = stage_environment._GENERATION_WORKER.replace(anchor, anchor + setup)
    monkeypatch.setattr(stage_environment, "_GENERATION_WORKER", worker)
    check_command_timeout(channel, tmp_path, monkeypatch, uncertain=case not in {"fdinfo", "no-mask"})
    assert marker.exists()


def check_command_timeout(channel, tmp_path, monkeypatch, *, uncertain):
    from reel import stage_environment, video

    runner = CliRunner()
    start_video(tmp_path, runner)
    (channel / "packs/demo/write.sh").write_text('echo "started" > started\nexec sleep 30\n')
    monkeypatch.setattr(video, "COMMAND_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(stage_environment, "COMMAND_CLEANUP_SECONDS", 1)
    started = monotonic()
    result = runner.invoke(main, ["tick", "rain"])
    assert monotonic() - started < 4
    assert (channel / "packs/demo/started").exists()
    assert result.exit_code == 1
    assert "timed out" in result.output
    staging = channel / "videos/rain/.staging"
    if uncertain:
        assert "could not confirm" in result.output
        assert (staging / "pending-command").exists()
        assert list(staging.glob("command-*"))
        return
    assert "could not confirm" not in result.output
    assert not (staging / "pending-command").exists()
    assert not list(staging.glob("command-*"))


@pytest.mark.usefixtures("private_fd_table")
@pytest.mark.skipif(sys.platform != "linux", reason="Linux pre-exec descriptor inheritance")
@pytest.mark.parametrize("operation", ["pack", "tick", "publication"])
@pytest.mark.parametrize("kill_owner", [False, True])
def test_stalled_observer_cannot_retain_locks(channel, tmp_path, operation, kill_owner):
    from reel.stage_environment import command_pid_namespace

    start_video(tmp_path, CliRunner())
    staging = channel / "videos/rain/.staging"
    staging.mkdir(exist_ok=True)
    journal = staging / "pending-command"
    marker = channel / "packs/demo/local-change"
    marker.touch()
    if operation != "publication":
        scratch = staging / "command-pending"
        scratch.mkdir()
        (scratch / "partial").touch()
        generation = "v1:76bb167a-f018-49d3-b549-6ad26eb60e9d:1"
        record = f"12345 {command_pid_namespace()} command-pending {generation}\n"
        journal.write_text(record)

    # The observer's child stops after fork but before CPython closes FDs.
    # Its parent cannot obtain a Popen handle until the handshake completes.
    script = """\
import os
import select
import subprocess
import sys
from click.testing import CliRunner
from reel import stage_environment
from reel.cli import main

launch = subprocess.Popen
def stall():
    fd = os.open("release-observer", os.O_RDONLY)
    os.close(os.open("observer-forked", os.O_CREAT | os.O_WRONLY, 0o600))
    select.select([fd], [], [], 15)
    os.close(os.open("observer-finished", os.O_CREAT | os.O_WRONLY, 0o600))
    os._exit(1)

def intercept(args, **kwargs):
    if stage_environment._GENERATION_WORKER in args:
        kwargs["preexec_fn"] = stall
    return launch(args, **kwargs)

def probe(group, sig):
    assert group == 12345 and sig == 0

subprocess.Popen = intercept
os.killpg = probe
result = CliRunner().invoke(main, sys.argv[1:])
print(result.output, flush=True)
sys.exit(result.exit_code)
"""
    command = ["pack", "update", "demo", "--force"] if operation == "pack" else ["tick", "rain"]
    fifo = channel / "release-observer"
    os.mkfifo(fifo)
    release = os.open(fifo, os.O_RDWR)
    output = tmp_path / "owner-output"
    with output.open("wb") as log:
        owner = subprocess.Popen(
            [sys.executable, "-c", script, *command], cwd=channel, stdout=log, stderr=log, shell=False
        )
    try:
        deadline = monotonic() + 6
        while not (channel / "observer-forked").exists() and owner.poll() is None and monotonic() < deadline:
            sleep(0.01)
        assert (channel / "observer-forked").exists(), output.read_text()
        if kill_owner:
            # Do not trade the leak for an unlocked observation window.
            with (staging / "tick.lock").open("a") as lock, pytest.raises(BlockingIOError):
                flock(lock, LOCK_EX | LOCK_NB)
            if operation == "pack":
                packs = os.open(channel / "packs", os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with pytest.raises(BlockingIOError):
                        flock(packs, LOCK_EX | LOCK_NB)
                finally:
                    os.close(packs)
            owner.kill()
            assert owner.wait(timeout=3) == -signal.SIGKILL
        elif operation == "publication":
            assert owner.wait(timeout=5) == 0, output.read_text()
        else:
            assert owner.wait(timeout=4) == 1, output.read_text()
            assert "running" in output.read_text()
        # This test process is independent of both the CLI and its observer.
        # A waiting bootstrap must see EOF on owner death and drop tick.lock.
        packs = os.open(channel / "packs", os.O_RDONLY | os.O_DIRECTORY)
        try:
            flock(packs, LOCK_EX | LOCK_NB)
            with (staging / "tick.lock").open("a") as lock:
                deadline = monotonic() + 2
                while True:
                    try:
                        flock(lock, LOCK_EX | LOCK_NB)
                        break
                    except BlockingIOError:
                        if monotonic() >= deadline:
                            raise
                        sleep(0.01)
        finally:
            os.close(packs)
        assert not (channel / "observer-finished").exists()
        assert marker.exists()
        if operation != "publication":
            assert journal.read_text() == record
            assert (scratch / "partial").exists()
    finally:
        os.write(release, b"x")
        os.close(release)
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=3)


def install_generation_view(stage_environment, directory, case, recovering, ticks):
    # Runs inside the isolated interpreter. Vary the kernel inputs while keeping
    # real descriptors, process lifetimes and the production journal writer.
    import os
    from ctypes import CDLL
    from pathlib import Path
    from struct import pack_into
    from types import SimpleNamespace

    if case == "killed-newer" and recovering and sys.argv[5] == "killed":
        # A replacement group is still live; its scan cannot prove old work stopped.
        raise PermissionError("Replacement group is inaccessible")
    tmp_path = Path(directory)
    for entry in Path("/proc/self/fd").iterdir():
        if int(entry.name) > 2 and entry.exists():
            (tmp_path / "inherited").touch()
    mounts = tmp_path / "mountinfo"
    covered = tmp_path / "covered"
    open_fd, read_fd = os.open, os.read
    replies = {}

    def stall():
        from threading import Event

        (tmp_path / "entered").touch()
        Event().wait(3)
        (tmp_path / "overdue").touch()

    def statx(fd, path, flags, mask, result):
        if recovering and case == "blocked-statx" and fd in leaders:
            stall()
        stat = os.fstat(fd)
        foreign = os.path.samestat(stat, covered.stat()) or os.path.samestat(stat, os.stat("/dev/null"))
        pack_into("=I", result, 0, 0 if recovering and case == "no-mount-id" else 0x1000)
        pack_into("=Q", result, 144, 23 if foreign else 22)
        return 0

    libc = SimpleNamespace(fstatfs=CDLL(None).fstatfs, statx=statx)
    if recovering and case == "no-statx":
        del libc.statx
    stage_environment.CDLL = lambda name: libc

    leaders = {}

    def open_proc(path, flags, *args, **kwargs):
        fault = case if recovering else None
        source = "/proc/version"
        if (
            (case == "blocked-publication" and not recovering and path == "stat")
            or (case == "blocked-publication-mountinfo" and not recovering and path == "mountinfo")
            or (fault == "blocked-stat" and path == "stat")
            or (fault == "blocked-mountinfo" and path == "mountinfo")
        ):
            stall()
        # A covering directory can redirect a child back onto the correct
        # procfs mount. A check of only the final file will miss the switch.
        if (path == str(os.getpid()) and fault == "reader-mount") or (path == "ns" and fault == "ns-mount"):
            return open_fd(covered, flags, *args, **kwargs)
        # Only the generation query needs a synthetic leader. Post-kill
        # verification inspects the actual processes in the isolated observer.
        if (
            isinstance(path, str)
            and path.isdecimal()
            and path != str(os.getpid())
            and "dir_fd" in kwargs
            and sys.argv[5] == "generation"
        ):
            fd = open_fd("self", flags & ~os.O_NOFOLLOW, *args, **kwargs)
            leaders[fd] = path
            return fd
        if path == "mountinfo":
            if fault == "restricted":
                raise PermissionError
            return open_fd(mounts, flags, *args, **kwargs)
        if path == "sys" and fault == "visible-mount":
            (tmp_path / "unsafe-descent").touch()
        if path == "kernel" and fault == "ancestor-mount":
            return open_fd(covered, flags, *args, **kwargs)
        if path == "random" and fault == "ancestor-mount":
            (tmp_path / "unsafe-descent").touch()
        if path == "boot_id":
            if case in {"legacy", "legacy-gone"} and not recovering:
                raise PermissionError
            data = b"76bb167a-f018-49d3-b549-6ad26eb60e9d\n"
            if fault == "other-boot":
                data = b"8" + data[1:]
            if fault == "boot-mount":
                source = "/dev/null"
        elif path in ("time", "time_for_children"):
            different = path == "time_for_children" and fault == "time-for-children"
            return open_fd("mnt" if different else "pid", flags, *args, **kwargs)
        elif path == "timens_offsets":
            data = b"boottime 1 0\n" if fault == "clock-offset" else b"boottime 0 0\n"
            if fault == "duplicate-offset":
                data *= 2
        elif path == "stat" and kwargs.get("dir_fd") in leaders:
            if fault == "leader-gone":
                raise FileNotFoundError
            if fault == "unreadable":
                raise PermissionError
            if fault == "stat-mount":
                source = "/dev/null"
            leader = leaders[kwargs["dir_fd"]]
            process = "1" if fault == "other-pid" else leader
            group = "1" if fault == "other-group" else leader
            session = "1" if fault == "other-session" else leader
            data = f"{process} (a ) tricky\nname) S 1 {group} {session} ".encode()
            data += b"0 " * 15 + f"{ticks} 0\n".encode()
            if fault == "bad-stat":
                data = data[:10]
        else:
            return open_fd(path, flags, *args, **kwargs)
        fd = open_fd(source, flags, *args, **kwargs)
        replies[fd] = data
        return fd

    def read_proc(fd, size):
        if fd in replies:
            return replies.pop(fd)
        return read_fd(fd, size)

    os.open = open_proc
    os.read = read_proc


@pytest.mark.usefixtures("private_fd_table")
@pytest.mark.skipif(sys.platform != "linux", reason="Linux command group generations")
@pytest.mark.parametrize("consumer", ["tick", "pack"])
@pytest.mark.parametrize(
    "case",
    [
        "newer",
        "blocked-publication",
        "blocked-publication-mountinfo",
        "blocked-publication-launch",
        "blocked-launch",
        "no-private-table",
        "denied-private-table",
        "blocked-stat",
        "blocked-statx",
        "blocked-mountinfo",
        "same",
        "older",
        "leader-gone",
        "denied",
        "unreadable",
        "other-pid",
        "other-group",
        "other-session",
        "bad-stat",
        "other-boot",
        "other-namespace",
        "other-thread",
        "time-for-children",
        "clock-offset",
        "duplicate-offset",
        "boot-mount",
        "ancestor-mount",
        "reader-mount",
        "ns-mount",
        "visible-mount",
        "stat-mount",
        "no-statx",
        "no-mount-id",
        "restricted",
        "legacy",
        "legacy-gone",
        "bad-token",
        "truncated",
        "extra",
        "locked",
        "killed",
        "killed-newer",
    ],
)
def test_reused_command_group(channel, tmp_path, monkeypatch, consumer, case):
    from inspect import getsource
    from threading import Event

    from reel import stage_environment

    if os.uname().machine not in {"x86_64", "aarch64"} or sys.maxsize < 2**32:
        pytest.skip("No command generation support on this Linux ABI")

    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    staging = video / ".staging"
    journal = staging / "pending-command"
    pack = channel / "packs/demo"
    marker = pack / "local-change"
    marker.touch()
    published = []
    replace = Path.replace
    mounts = tmp_path / "mountinfo"
    mounts.write_text("22 20 0:7 / /proc rw - proc proc rw\n")
    covered = tmp_path / "covered"
    covered.mkdir()
    worker = stage_environment._GENERATION_WORKER
    resolve = Path.resolve
    launch = subprocess.Popen
    release = Event()
    finished = Event()

    def guard_lookup(path, *args, **kwargs):
        if path == Path(stage_environment.__file__):
            (tmp_path / "parent-lookup").touch()
        return resolve(path, *args, **kwargs)

    def stalled_launch(args, **kwargs):
        if stage_environment._GENERATION_WORKER not in args:
            return launch(args, **kwargs)
        # Model the blocking exec handshake, not a stall after communicate starts.
        (tmp_path / "entered").touch()
        if not release.wait(3):
            (tmp_path / "overdue").touch()
        finished.set()
        raise OSError("Observer exec unavailable")

    def observe(recovering, ticks):
        if case in {"no-private-table", "denied-private-table"}:
            from types import SimpleNamespace

            libc = SimpleNamespace()
            if case == "denied-private-table":
                libc.close_range = lambda *args: -1
            monkeypatch.setattr(stage_environment, "CDLL", lambda name: libc)
            monkeypatch.setattr(subprocess, "Popen", stalled_launch)
        if case == ("blocked-launch" if recovering else "blocked-publication-launch"):
            monkeypatch.setattr(subprocess, "Popen", stalled_launch)
        if case == "newer":
            monkeypatch.setattr(Path, "resolve", guard_lookup)
        setup = getsource(install_generation_view)
        setup += f"\ninstall_generation_view(stage_environment, {str(tmp_path)!r}, {case!r}, "
        setup += f"{recovering}, {ticks})\n"
        anchor = "from reel import stage_environment\n"
        monkeypatch.setattr(stage_environment, "_GENERATION_WORKER", worker.replace(anchor, anchor + setup))

    def capture_record(path, target):
        result = replace(path, target)
        if target == journal:
            published.append(journal.read_bytes())
        return result

    observe(False, 100)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", capture_record)
        if case == "killed":
            waitid = os.waitid

            def interrupt(*args):
                os.waitid = waitid
                observe(False, 150)
                raise KeyboardInterrupt

            patch.setattr(os, "waitid", interrupt)
        first = runner.invoke(main, ["tick", "rain"])
    if case == "killed":
        assert first.exit_code == 1, first.output
        assert published[1] == published[0] + b"killed\n"
    else:
        assert first.exit_code == 0, first.output

    if case == "blocked-publication-launch":
        release.set()
        assert finished.wait(1)
    assert not (tmp_path / "parent-lookup").exists()
    if case in {"no-private-table", "denied-private-table"}:
        assert not (tmp_path / "entered").exists()
        assert len(published[0].split()) == 3
    if case.startswith("blocked-publication"):
        assert (tmp_path / "entered").exists()
        assert not (tmp_path / "overdue").exists()
        assert len(published[0].split()) == 3

    # Replay the actual atomic publication as left by termination before SIGKILL.
    record = published[1] if case == "killed" else published[0]
    pid, namespace, scratch_name, *_ = record.split()
    if case == "killed-newer":
        record += b"killed\n"
    elif case == "other-namespace":
        record = record.replace(namespace, b"1:1", 1)
    elif case == "other-thread":
        monkeypatch.setattr(stage_environment, "get_native_id", lambda: os.getpid() + 1)
    elif case == "bad-token":
        record = record.replace(b"v1:", b"v2:")
    elif case == "truncated":
        record = record[:-1]
    elif case == "extra":
        record += b"killed\nextra"
    scratch = staging / scratch_name.decode()
    scratch.mkdir()
    (scratch / "partial").touch()
    journal.write_bytes(record)
    observe(True, {"same": 100, "older": 99, "killed": 100}.get(case, 200))
    if case == "visible-mount":
        with mounts.open("a") as stream:
            stream.write("23 22 0:8 / /proc/sys/kernel ro - proc proc ro\n")
    probes = []

    def probe(group, sig):
        assert group == int(pid)
        assert sig == 0
        probes.append(group)
        if case == "denied":
            raise PermissionError
        if case == "legacy-gone":
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", probe)
    monkeypatch.setattr(stage_environment, "killpg", probe)
    command = ["tick", "rain"] if consumer == "tick" else ["pack", "update", "demo", "--force"]
    with (staging / "tick.lock").open("a") as lock:
        if case == "locked":
            flock(lock, LOCK_EX | LOCK_NB)
        result = runner.invoke(main, command)
    if case == "blocked-launch":
        release.set()
        assert finished.wait(1)
    assert not (tmp_path / "parent-lookup").exists()
    assert not (tmp_path / "unsafe-descent").exists()
    assert not (tmp_path / "inherited").exists()
    if case in {"blocked-stat", "blocked-mountinfo", "blocked-statx", "blocked-launch"}:
        assert (tmp_path / "entered").exists()
        assert not (tmp_path / "overdue").exists()
    if case not in {"newer", "legacy-gone", "killed", "killed-newer"}:
        assert result.exit_code == 1, result.output
        if case in {"bad-token", "truncated", "extra"}:
            assert "Cannot confirm the pending command stopped" in result.output
        else:
            assert ("already running" if consumer == "tick" else "is running") in result.output
        assert journal.read_bytes() == record
        assert (scratch / "partial").exists()
        assert marker.exists()
        assert (video / "artifacts/write/script.md").read_text() == "Make a scene about rain.\n"
        return
    assert result.exit_code == 0, result.output
    assert probes
    assert not journal.exists()
    assert not scratch.exists()
    if consumer == "pack":
        assert not marker.exists()
    else:
        assert (video / "artifacts/write/script.md").read_text() == "Make a scene about rain.\n"


def test_tick_recovers_after_termination_during_command_record_publication(channel, tmp_path):
    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text(
        """\
[ ! -f rendered ] || exit 3
touch rendered
cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"
"""
    )

    tick = subprocess.run(
        [
            sys.executable,
            "-c",
            """\
import sys
from reel import stage_environment
from reel.cli import main

fault = '''
import os
import signal
from pathlib import Path

open_path = Path.open
def stop_when_record_opens(path, mode="r", *args, **kwargs):
    stream = open_path(path, mode, *args, **kwargs)
    if path.name == "pending-command" and mode == "xb":
        if sys.platform == "darwin":
            os.kill(os.getppid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)
    return stream

Path.open = stop_when_record_opens
'''
if sys.platform == "darwin":
    stage_environment._SUPERVISOR_WORKER = stage_environment._SUPERVISOR_WORKER.replace(
        "mode, _, *args", fault + "mode, _, *args",
    )
else:
    exec(fault)
main()
""",
            "tick",
            "rain",
        ],
        cwd=channel,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        shell=False,
    )

    assert tick.returncode == -signal.SIGTERM, tick.stderr
    assert not (pack / "rendered").exists()
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "Make a scene about rain.\n"


@pytest.mark.parametrize(
    "stop",
    [
        "sigint",
        "startup-sigint",
        "startup-zombie-sigint",
        "exit-sigint",
        "reap-sigint",
        pytest.param(
            "external-exit-sigint",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="Darwin supervisor handshake"),
        ),
        "timeout",
        "large-timeout",
        "missed-child",
        pytest.param(
            "missed-fork",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process snapshot"),
        ),
        pytest.param(
            "restricted-zombie",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process info permissions"),
        ),
        pytest.param(
            "missed-thread",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux zombie thread-group leader"),
        ),
    ],
)
def test_stopping_a_command_stops_its_child_and_preserves_the_artifact(
    channel, tmp_path, stop, private_fd_table_available
):
    # reap-sigint arrives after completion and needs no post-kill observation.
    if sys.platform == "linux" and stop != "reap-sigint" and not private_fd_table_available:
        pytest.skip("Confirmed command cleanup requires an isolated procfs observer")
    runner = CliRunner()
    start_video(tmp_path, runner)
    initial = runner.invoke(main, ["tick", "rain"])
    assert initial.exit_code == 0, initial.output
    set_max_retries(channel, 1)
    pack = channel / "packs/demo"
    video = channel / "videos/rain"
    official = video / "artifacts/write/script.md"
    previous = official.read_bytes()
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stage = config["pipelines"]["text"]["stages"][0]
    stage.update(command=[sys.executable, "write.py"], uses=["write.py"])
    manifest.write_text(yaml.safe_dump(config))
    (pack / "write.py").write_text(
        """\
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

resume = Path("resume")

def hold_resources(threaded=False):
    with Path("child.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if threaded:
            # Field 3 comes after the parenthesized executable name.
            while Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                time.sleep(0.01)
        Path("child-ready").touch()
        while not resume.exists():
            time.sleep(0.03)

if sys.argv[1:] == ["missed-thread"]:
    from ctypes import CDLL
    from threading import Thread

    libc = CDLL(None)
    # PR_SET_NAME: the parenthesized comm field in /proc/PID/stat may contain ')'.
    if libc.prctl(15, b"render ) thread", 0, 0, 0) != 0:
        raise RuntimeError("Could not set the renderer's process name.")
    Thread(target=hold_resources, args=(True,)).start()
    # The worker stays live, even though ps sees the process leader as a zombie.
    # libc exits this underlying thread without shutting down the interpreter.
    libc.pthread_exit(None)
elif sys.argv[1:]:
    hold_resources()
else:
    staged = Path(os.environ["REEL_STAGING"]) / "script.md"
    if Path("retry").exists():
        staged.write_text("Replacement\\n")
    else:
        staged.write_text("Partial output\\n")
        stop = os.environ["STOP"]
        if stop == "large-timeout":
            os.lseek(1, 32 * 1024 * 1024, os.SEEK_SET)
        print("Waiting for renderer", flush=True)
        child = subprocess.Popen(
            [sys.executable, __file__, stop], close_fds=stop != "reap-sigint", shell=False,
        )
        if stop == "external-exit-sigint":
            while not Path("leader-exit").exists():
                time.sleep(0.01)
        elif stop in {"exit-sigint", "reap-sigint"}:
            while not Path("child-ready").exists():
                time.sleep(0.01)
        else:
            child.wait()
"""
    )
    tick = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """\
import os
import sys
from click.testing import CliRunner
from reel import stage_environment, video
from reel.cli import main

stop = os.environ["STOP"]
video.COMMAND_TIMEOUT_SECONDS = 30 if stop.endswith("sigint") else 0.75
if stop == "large-timeout":
    temporary_file = video.TemporaryFile
    class BudgetedLog:
        def __enter__(self):
            self.stream = temporary_file(mode="w+", encoding="utf-8", errors="replace")
            return self
        def __exit__(self, *args):
            self.stream.close()
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def read(self, size=-1):
            if not 0 <= size <= 8192:
                raise MemoryError("The large renderer log exceeded the read budget.")
            return self.stream.read(size)
    video.TemporaryFile = lambda **kwargs: BudgetedLog()

fault = '''
import errno
import os
import signal
import sys
from ctypes import set_errno
from pathlib import Path
from subprocess import run
from time import monotonic, sleep

def await_leader_zombie(pid):
    deadline = monotonic() + 2
    while monotonic() < deadline:
        status = run(
            ["/bin/ps", "-p", str(pid), "-o", "stat="],
            capture_output=True, text=True, check=True, shell=False,
        ).stdout.strip()
        if status.startswith("Z"):
            return
        sleep(0.01)
    raise AssertionError("The command leader did not become a zombie.")
if stop == "startup-sigint":
    launch = stage_environment.Popen
    def interrupt_startup(*args, **kwargs):
        process = launch(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGINT)
        return process
    stage_environment.Popen = interrupt_startup
elif stop == "startup-zombie-sigint":
    launch = stage_environment.Popen
    send_request = stage_environment._send_command_request
    leader = None
    def capture_leader(*args, **kwargs):
        global leader
        leader = launch(*args, **kwargs)
        return leader
    def interrupt_after_transfer(*args):
        remaining = send_request(*args)
        if remaining is not None:
            return remaining
        deadline = monotonic() + 2
        while not Path("packs/demo/child-ready").is_file():
            if monotonic() >= deadline:
                raise AssertionError("The renderer child did not start.")
            sleep(0.01)
        os.kill(leader.pid, signal.SIGKILL)
        await_leader_zombie(leader.pid)
        def signal_pinned_group(pgid, sig):
            # A direct child PID must still exist when cleanup signals
            # the group, even if the command leader has already exited.
            os.kill(pgid, 0)
            os.killpg(pgid, sig)
        stage_environment.killpg = signal_pinned_group
        os.kill(os.getpid(), signal.SIGINT)
        return remaining
    stage_environment.Popen = capture_leader
    stage_environment._send_command_request = interrupt_after_transfer
elif stop == "exit-sigint":
    def interrupt_before_restoring(signum, handler):
        # The last wait probe already saw the leader exit. Interrupt as the
        # temporary handler is being removed, before restoration completes.
        if handler is signal.default_int_handler:
            stage_environment.signal = signal.signal
            os.kill(os.getpid(), signum)
        return signal.signal(signum, handler)
    stage_environment.signal = interrupt_before_restoring
elif stop == "reap-sigint":
    launch = stage_environment.Popen
    def interrupt_during_reap(*args, **kwargs):
        process = launch(*args, **kwargs)
        wait = process.wait
        def reap(*args, **kwargs):
            process.wait = wait
            os.kill(os.getpid(), signal.SIGINT)
            return wait(*args, **kwargs)
        process.wait = reap
        return process
    stage_environment.Popen = interrupt_during_reap
elif stop == "restricted-zombie":
    libproc = stage_environment._darwin_libproc()
    pidinfo = libproc.proc_pidinfo
    def restricted_pidinfo(pid, flavor, *args):
        if flavor == 18:  # PROC_PIDT_BSDINFOWITHUNIQID requires the same effective UID.
            set_errno(errno.EPERM)
            return 0
        return pidinfo(pid, flavor, *args)
    libproc.proc_pidinfo = restricted_pidinfo
elif stop.startswith("missed-"):
    if stop == "missed-thread":
        def forbid_ps(event, args):
            if event == "subprocess.Popen" and Path(os.fsdecode(args[0])).name == "ps":
                raise FileNotFoundError(errno.ENOENT, "ps is not installed", args[0])
        sys.addaudithook(forbid_ps)
    def miss_child_once(pgid, sig):
        # Model a child not in the kernel's first signal-delivery snapshot.
        stage_environment.killpg = os.killpg
        os.kill(pgid, sig)
        if stop == "missed-thread":
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOWAIT)
        elif stop == "missed-fork":
            group_members = stage_environment._darwin_group_members
            def first_membership(group):
                # By the time states are checked the parent is dead, but the
                # first membership list did not yet contain the child.
                await_leader_zombie(pgid)
                stage_environment._darwin_group_members = group_members
                return [pgid]
            stage_environment._darwin_group_members = first_membership
    stage_environment.killpg = miss_child_once
'''
if sys.platform == "darwin":
    fault = f"stop = {stop!r}\\n" + fault
    stage_environment._SUPERVISOR_WORKER = stage_environment._SUPERVISOR_WORKER.replace(
        "mode, _, *args", fault + "mode, _, *args",
    )
else:
    exec(fault)

if stop == "external-exit-sigint":
    from pathlib import Path
    from select import select
    from socket import MSG_PEEK
    from time import monotonic, sleep

    probe = stage_environment._darwin_exit_probe
    socketpair = stage_environment.socketpair
    controller = None

    def capture_controller():
        global controller
        controller, worker = socketpair()
        return controller, worker

    def pause_cli(pid):
        observe = probe(pid)
        paused = False
        def poll():
            nonlocal paused
            if not paused and Path("packs/demo/child-ready").exists():
                paused = True
                Path("packs/demo/cli-paused").touch()
                if not select([controller], [], [], 3)[0]:
                    raise AssertionError("The supervisor did not reach command completion.")
                if not controller.recv(1, MSG_PEEK):
                    # Without a completion handshake, the acknowledgement
                    # socket closes when the supervisor exits.
                    deadline = monotonic() + 2
                    while not observe() and monotonic() < deadline:
                        sleep(0.01)
            return observe()
        return poll

    stage_environment.socketpair = capture_controller
    stage_environment._darwin_exit_probe = pause_cli

result = CliRunner().invoke(main, ["tick", "rain"])
sys.stdout.write(result.output)
sys.exit(result.exit_code)
""",
        ],
        cwd=channel,
        env={**os.environ, "STOP": stop},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        shell=False,
    )
    try:
        ready = pack / "child-ready"
        if stop in {"sigint", "external-exit-sigint"}:
            marker = pack / "cli-paused" if stop == "external-exit-sigint" else ready
            deadline = monotonic() + 4
            while not marker.is_file() and tick.poll() is None and monotonic() < deadline:
                sleep(0.01)
            assert marker.is_file(), "The renderer did not reach the interruption point."
            tick.send_signal(signal.SIGINT)
            if stop == "external-exit-sigint":
                (pack / "leader-exit").touch()

        output, _ = tick.communicate(timeout=4)
        if stop == "startup-sigint":
            assert not ready.exists(), output
        else:
            assert ready.is_file(), output
        with (pack / "child.lock").open("a") as lock:
            if stop == "reap-sigint":
                # The leader had already completed. SIGINT must not kill its
                # background child, even though it inherited the video lock.
                with pytest.raises(BlockingIOError):
                    flock(lock, LOCK_EX | LOCK_NB)
            else:
                # Earlier interruption and timeout must release the child's resources.
                try:
                    flock(lock, LOCK_EX | LOCK_NB)
                except BlockingIOError:
                    pytest.fail("The renderer child survived tick.")
        assert tick.returncode == 1, output
        attempt = json.loads((video / "state.json").read_text())["stages"]["write"]
        if stop.endswith("sigint"):
            assert "Aborted!" in output
            assert attempt["status"] == "running"
        else:
            assert "Command timed out after 0.75 seconds" in output
            assert "Waiting for renderer" in output
            assert attempt["status"] == "failed"
            assert attempt["failures"] == 1
            assert "Command timed out after 0.75 seconds" in attempt["error"]
        assert official.read_bytes() == previous
        (pack / "retry").touch()
        retried = runner.invoke(main, ["tick", "rain"])
        assert retried.exit_code == 0, retried.output
        assert official.read_text() == "Replacement\n"
        assert "write: complete" in runner.invoke(main, ["status", "rain"]).output
    finally:
        (pack / "leader-exit").touch()
        (pack / "resume").touch()
        if tick.poll() is None:
            tick.kill()
            tick.communicate(timeout=4)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs visibility")
@pytest.mark.parametrize("hidepid", ["1", "2", "noaccess", "invisible", "not_ptraceable"])
def test_tick_refuses_to_launch_a_command_with_restricted_procfs(channel, tmp_path, monkeypatch, hidepid):
    import builtins
    from io import StringIO

    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text('touch command-started\ncat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    open_file = builtins.open

    def read_mounts(file, *args, **kwargs):
        if file == "/proc/self/mountinfo":
            return StringIO(f"22 20 0:7 / /proc rw - proc proc rw,hidepid={hidepid}\n")
        return open_file(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", read_mounts)
        result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1, result.output
    assert "requires unrestricted /proc" in result.output
    assert not (pack / "command-started").exists()
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (pack / "command-started").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs visibility")
@pytest.mark.parametrize("visible", [True, False])
def test_tick_uses_the_visible_mount_when_procfs_mounts_are_stacked(channel, tmp_path, monkeypatch, visible):
    import builtins
    from io import StringIO

    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text('touch command-started\ncat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    open_file = builtins.open

    def read_mounts(file, *args, **kwargs):
        if file == "/proc/self/mountinfo":
            upper = "rw" if visible else "rw,hidepid=invisible"
            lower = "rw,hidepid=invisible" if visible else "rw"
            return StringIO(
                f"23 22 0:8 / /proc rw - proc proc {upper}\n22 20 0:7 / /proc rw - proc proc {lower}\n"
            )
        return open_file(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", read_mounts)
    result = runner.invoke(main, ["tick", "rain"])

    if visible:
        assert result.exit_code == 0, result.output
        assert (pack / "command-started").exists()
    else:
        assert result.exit_code == 1, result.output
        assert "requires unrestricted /proc" in result.output
        assert not (pack / "command-started").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs visibility")
def test_tick_keeps_the_inherited_lock_if_procfs_visibility_is_lost(channel, tmp_path, monkeypatch):
    import builtins
    from io import StringIO

    from reel import stage_environment, video

    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text(
        """\
if [ -e release ]; then
    cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"
    exit
fi
(
    touch child-started
    while [ ! -e release ]; do sleep 0.02; done
) &
wait
"""
    )
    open_file = builtins.open

    def restrict_after_dispatch(file, *args, **kwargs):
        if file == "/proc/self/mountinfo" and (pack / "child-started").exists():
            return StringIO("22 20 0:7 / /proc rw - proc proc rw,hidepid=invisible\n")
        return open_file(file, *args, **kwargs)

    def miss_child(pgid, sig):
        os.kill(pgid, sig)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(builtins, "open", restrict_after_dispatch)
            patch.setattr(stage_environment, "killpg", miss_child)
            patch.setattr(video, "COMMAND_TIMEOUT_SECONDS", 0.75)
            result = runner.invoke(main, ["tick", "rain"])
        assert (pack / "child-started").exists()
        assert result.exit_code == 1, result.output
        assert "Command timed out after 0.75 seconds" in result.output
        assert "could not confirm its process group stopped" in result.output
        assert "already running" in runner.invoke(main, ["tick", "rain"]).output
    finally:
        (pack / "release").touch()

    deadline = monotonic() + 4
    resumed = runner.invoke(main, ["tick", "rain"])
    while "already running" in resumed.output and monotonic() < deadline:
        sleep(0.02)
        resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output


@pytest.mark.parametrize(
    "stalled",
    [
        "leader",
        "child",
        pytest.param("native-signal", marks=pytest.mark.skipif(sys.platform != "darwin", reason="XNU")),
        pytest.param("native-probe", marks=pytest.mark.skipif(sys.platform != "darwin", reason="XNU")),
    ],
)
def test_tick_bounds_command_cleanup_without_releasing_live_staging(channel, tmp_path, stalled):
    runner = CliRunner()
    start_video(tmp_path, runner)
    initial = runner.invoke(main, ["tick", "rain"])
    assert initial.exit_code == 0, initial.output
    set_max_retries(channel, 1)
    pack = channel / "packs/demo"
    video = channel / "videos/rain"
    official = video / "artifacts/write/script.md"
    previous = official.read_bytes()
    (pack / "worker.py").write_text(
        """\
import os
import subprocess
import sys
from pathlib import Path
from time import sleep

if sys.argv[1:] == ["spawn"]:
    subprocess.Popen([sys.executable, __file__], close_fds=True, shell=False)
    sys.exit(0)

work = Path(os.environ["REEL_STAGING"])
Path("stalled-work").write_text(str(work))
release = Path("release").absolute()
while not release.exists():
    sleep(0.01)
(work / "worker-exited").touch()
"""
    )
    (pack / "write.sh").write_text(
        f"""\
if [ -e release ]; then
    printf 'Replacement\\n' > "$REEL_STAGING/script.md"
else
    printf 'Partial\\n' > "$REEL_STAGING/script.md"
    echo 'Waiting for a stalled renderer'
    if [ "$STALLED" = leader ]; then
        exec {quote(sys.executable)} worker.py
    else
        {quote(sys.executable)} worker.py spawn
        while [ ! -f stalled-work ]; do sleep 0.01; done
        while :; do sleep 0.01; done
    fi
fi
"""
    )
    tick = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """\
import os
import sys
from click.testing import CliRunner
from reel import stage_environment, video
from reel.cli import main

stalled = os.environ["STALLED"]
fault = '''
from pathlib import Path
from time import sleep

pack = Path("packs/demo")
real_killpg = os.killpg
def wait_for_native_call(pgid):
    while not (pack / "release-native-call").exists():
        sleep(0.01)
    os.kill(pgid, 0)
    (pack / "native-call-resumed").touch()

def stalled_killpg(pgid, sig):
    # Model a child which did not receive SIGKILL, or a call stuck inside XNU.
    if stalled != "leader":
        try:
            os.kill(pgid, sig)
        except ProcessLookupError:
            pass
    if stalled == "native-signal":
        wait_for_native_call(pgid)
        real_killpg(pgid, sig)

if stalled == "native-probe":
    group_members = stage_environment._darwin_group_members
    def blocked_members(pgid):
        wait_for_native_call(pgid)
        return group_members(pgid)
    stage_environment._darwin_group_members = blocked_members
stage_environment.killpg = stalled_killpg
'''
if sys.platform == "darwin":
    fault = f"stalled = {stalled!r}\\n" + fault
    stage_environment._SUPERVISOR_WORKER = stage_environment._SUPERVISOR_WORKER.replace(
        "mode, _, *args", fault + "mode, _, *args",
    )
else:
    exec(fault)
stage_environment.COMMAND_CLEANUP_SECONDS = 0.15
video.COMMAND_TIMEOUT_SECONDS = 0.75
result = CliRunner().invoke(main, ["tick", "rain"])
sys.stdout.write(result.output)
sys.exit(result.exit_code)
""",
        ],
        cwd=channel,
        env={**os.environ, "STALLED": stalled},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        shell=False,
    )
    try:
        output, _ = tick.communicate(timeout=4)
        assert tick.returncode == 1, output
        assert "Command timed out after 0.75 seconds" in output
        assert "could not confirm its process group stopped" in output
        assert "Waiting for a stalled renderer" in output
        attempt = json.loads((video / "state.json").read_text())["stages"]["write"]
        assert attempt["status"] == "failed"
        assert attempt["failures"] == 1
        assert "could not confirm its process group stopped" in attempt["error"]
        work = Path((pack / "stalled-work").read_text())
        assert (work / "script.md").read_text() == "Partial\n"
        assert official.read_bytes() == previous

        blocked = runner.invoke(main, ["tick", "rain"])
        assert blocked.exit_code == 1, blocked.output
        assert "already running" in blocked.output
        if stalled == "child":
            assert "a previous command is still stopping" in blocked.output
            if sys.platform == "darwin":
                probe_args = [
                    sys.executable,
                    "-c",
                    """\
import sys
from reel import stage_environment
from reel.cli import main

fault = '''
from pathlib import Path
from time import sleep

def fail_group_probe(pgid):
    Path(f"packs/demo/passive-probe-{failure}").touch()
    if failure == "error":
        raise PermissionError("Synthetic native process-table failure.")
    sleep(10)

stage_environment._darwin_group_members = fail_group_probe
'''
failure = sys.argv[1]
exec(fault)
fault = f"failure = {failure!r}\\n" + fault
stage_environment._SUPERVISOR_WORKER = stage_environment._SUPERVISOR_WORKER.replace(
    "mode, _, *args", fault + "mode, _, *args",
)
stage_environment.COMMAND_CLEANUP_SECONDS = 0.75
main(args=sys.argv[2:])
""",
                ]
                for failure, message in (
                    ("stalled", "Command group probe deadline"),
                    ("error", "Could not inspect the previous command group"),
                ):
                    probe = subprocess.run(
                        [*probe_args, failure, "tick", "rain"],
                        cwd=channel,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=4,
                        shell=False,
                    )
                    assert (pack / f"passive-probe-{failure}").is_file()
                    assert probe.returncode == 1, probe.stderr
                    assert message in probe.stderr
        if stalled != "leader":
            update = ["pack", "update", "demo", "--force"]
            blocked_update = runner.invoke(main, update)
            assert blocked_update.exit_code == 1, blocked_update.output
            assert "Cannot update pack 'demo' while video 'rain' is running." in blocked_update.output
            assert (pack / "worker.py").exists()
        assert (work / "script.md").is_file()

        (pack / "release-native-call").touch()
        if stalled.startswith("native-"):
            deadline = monotonic() + 4
            while not (pack / "native-call-resumed").exists() and monotonic() < deadline:
                sleep(0.02)
            assert (pack / "native-call-resumed").exists(), "The outstanding call lost the leader PID."
        (pack / "release").touch()
        deadline = monotonic() + 4
        if stalled == "child":
            updated = runner.invoke(main, update)
            while "is running" in updated.output and monotonic() < deadline:
                sleep(0.02)
                updated = runner.invoke(main, update)
            assert updated.exit_code == 0, updated.output
            assert not (pack / "worker.py").exists()
            assert not work.exists()
        resumed = runner.invoke(main, ["tick", "rain"])
        while "already running" in resumed.output and monotonic() < deadline:
            sleep(0.02)
            resumed = runner.invoke(main, ["tick", "rain"])
        assert resumed.exit_code == 0, resumed.output
        assert official.read_bytes() == (previous if stalled == "child" else b"Replacement\n")
        assert not work.exists()
    finally:
        (pack / "release-native-call").touch()
        (pack / "release").touch()
        if tick.poll() is None:
            tick.kill()
            tick.communicate(timeout=4)


@pytest.mark.parametrize("before", ["request", "exec"])
def test_tick_times_out_before_the_target_executable_starts(channel, tmp_path, before):
    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    (pack / "write.sh").write_text('touch target-started\ncat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            r"""
import os
import sys

from click.testing import CliRunner
from reel import stage_environment, video
from reel.cli import main

before = sys.argv[1]
fault = r'''
import subprocess
from pathlib import Path
from socket import SO_SNDBUF, SOL_SOCKET

stalled = Path("packs/demo/exec-stalled").resolve()
monotonic = stage_environment.monotonic
send_request = stage_environment._send_command_request
backpressure = False
buffer_limited = False
timed_out = False

def observe_backpressure(supervisor, pending, *, finish=True):
    global backpressure, buffer_limited
    if before == "request" and finish and not buffer_limited:
        supervisor.setsockopt(SOL_SOCKET, SO_SNDBUF, 4096)
        buffer_limited = True
    remaining = send_request(supervisor, pending, finish=finish)
    backpressure |= finish and remaining is pending
    return remaining

def expire_at_the_stall():
    global timed_out
    # Expire only after the injected stall, not during Python startup.
    if not timed_out:
        timed_out = (before == "exec" or backpressure) and stalled.is_file()
    return monotonic() + (30 if timed_out else 0)

stage_environment._send_command_request = observe_backpressure
stage_environment.monotonic = expire_at_the_stall

launch = subprocess.Popen
def block_target_exec(args, *other, **kwargs):
    if args[0] == sys.executable and "-c" in args:
        args = args.copy()
        bootstrap = args.index("-c") + 1
        if before == "request":
            # A bootstrap that never reads can fill the Unix socket.
            blocked = (
                'from pathlib import Path\n'
                'from time import sleep\n'
                'Path("packs/demo/exec-stalled").touch()\n'
                'sleep(10)\n'
            )
        else:
            blocked = (
                'import os\n'
                'import time\n'
                'def stalled_exec(*args):\n'
                '    with open("exec-stalled", "w"):\n'
                '        pass\n'
                '    time.sleep(10)\n'
                'os.execvpe = stalled_exec\n'
            )
        args[bootstrap] = blocked + args[bootstrap]
    return launch(args, *other, **kwargs)
stage_environment.Popen = block_target_exec
'''
if before == "request":
    for index in range(12):
        os.environ[f"REEL_TEST_LONG_{index}"] = "a" * (60 * 1024)

if sys.platform == "darwin":
    fault = f"before = {before!r}\n" + fault
    stage_environment._SUPERVISOR_WORKER = stage_environment._SUPERVISOR_WORKER.replace(
        "mode, _, *args", fault + "mode, _, *args",
    )
else:
    exec(fault)
video.COMMAND_TIMEOUT_SECONDS = 30
result = CliRunner().invoke(main, ["tick", "rain"])
sys.stdout.write(result.output)
sys.exit(result.exit_code)
""",
            before,
        ],
        cwd=channel,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=7,
        shell=False,
    )
    assert result.returncode == 1, result.stdout
    assert "Command timed out after 30 seconds" in result.stdout
    assert (pack / "exec-stalled").is_file(), result.stdout
    assert not (pack / "target-started").exists()
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert (pack / "target-started").exists()


def test_tick_reports_spawn_errors_and_preserves_command_arguments_and_environment(
    channel, tmp_path, monkeypatch
):
    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stage = config["pipelines"]["text"]["stages"][0]
    stage["command"] = ["./not-a-renderer"]
    manifest.write_text(yaml.safe_dump(config))

    failed = runner.invoke(main, ["tick", "rain"])

    assert failed.exit_code == 1, failed.output
    assert "[Errno 2] No such file or directory: './not-a-renderer'" in failed.output

    stage["command"] = ["sh", "write.sh", "--literal ; argument", ""]
    manifest.write_text(yaml.safe_dump(config))
    monkeypatch.setenv("REEL_EXEC_VALUE", "test environment value")
    (pack / "write.sh").write_text(
        """\
[ "$#" -eq 2 ] &&
[ "$1" = "--literal ; argument" ] &&
[ -z "$2" ] &&
[ "$REEL_IN_STAGE" = 1 ] &&
[ "$REEL_EXEC_VALUE" = "test environment value" ] &&
[ -z "${REEL_EXEC_REEL_EXEC_VALUE+x}" ] &&
printf 'from pack\\n' > "$REEL_STAGING/script.md"
"""
    )
    completed = runner.invoke(main, ["tick", "rain"])

    assert completed.exit_code == 0, completed.output
    assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "from pack\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin isolated supervisor")
@pytest.mark.parametrize("system_site_venv", [False, True], ids=["base-python", "system-site-venv"])
def test_tick_runs_when_the_harness_uses_user_site_dependencies(channel, tmp_path, system_site_venv):
    from sysconfig import get_path
    from venv import EnvBuilder

    start_video(tmp_path, CliRunner())
    if system_site_venv:
        environment = tmp_path / "venv"
        EnvBuilder(system_site_packages=True).create(environment)
        python = str(environment / "bin/python")
    else:
        python = str(Path(sys.executable).resolve())
    env = {
        **os.environ,
        "PYTHONUSERBASE": str(tmp_path / "user"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    env.pop("PYTHONNOUSERSITE", None)
    user_site = Path(
        subprocess.check_output(
            [python, "-m", "site", "--user-site"], env=env, text=True, timeout=5, shell=False
        ).strip()
    )
    user_site.parent.mkdir(parents=True)
    user_site.symlink_to(get_path("purelib"), target_is_directory=True)

    result = subprocess.run(
        [
            python,
            "-c",
            """\
import site
from pathlib import Path
import pydantic
from reel.cli import main

assert Path(pydantic.__file__).parents[1] == Path(site.getusersitepackages())
main()
""",
            "tick",
            "rain",
        ],
        cwd=channel,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
        shell=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (channel / "videos/rain/artifacts/write/script.md").read_text() == "Make a scene about rain.\n"


def test_tick_preserves_native_command_bytes_across_bootstrap_locales(channel, tmp_path, monkeypatch):
    from reel import stage_environment

    native_channel = tmp_path / "café"
    channel.rename(native_channel)
    monkeypatch.chdir(native_channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = native_channel / "packs/demo"
    tools = pack / "outils-é"
    tools.mkdir()
    (tools / "rénder").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{tools.name}:{os.environ.get('PATH', os.defpath)}")
    env_key = "REEL_CAFÉ"
    monkeypatch.setenv(env_key, "été")
    monkeypatch.setitem(os.environb, b"REEL_NATIVE", b"\xe9\xff")

    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stage = config["pipelines"]["text"]["stages"][0]
    stage["command"] = ["rénder", "observe.py", "été", os.fsencode(env_key).hex()]
    stage["uses"] = ["observe.py"]
    manifest.write_text(yaml.safe_dump(config))
    (pack / "observe.py").write_text(
        """\
import os
import sys
from pathlib import Path

values = (
    os.getcwdb(),
    os.fsencode(sys.argv[1]),
    os.environb[bytes.fromhex(sys.argv[2])],
    os.environb[b"REEL_NATIVE"],
)
(Path(os.environ["REEL_STAGING"]) / "script.md").write_text("\\n".join(value.hex() for value in values))
"""
    )

    if sys.platform == "linux":
        launch = stage_environment.Popen

        def ascii_bootstrap(args, **kwargs):
            code = args.index("-c") + 1
            args = args.copy()
            args[code] = 'import sys; assert sys.getfilesystemencoding() == "ascii"\n' + args[code]
            args[1:1] = ["-X", "utf8=0"]
            kwargs["env"] = {**kwargs["env"], "LC_ALL": "C"}
            return launch(args, **kwargs)

        monkeypatch.setattr(stage_environment, "Popen", ascii_bootstrap)

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    expected = [os.fsencode(pack.resolve()), os.fsencode("été"), os.fsencode("été"), b"\xe9\xff"]
    artifact = native_channel / "videos/rain/artifacts/write/script.md"
    assert artifact.read_text().splitlines() == [value.hex() for value in expected]


def test_tick_accepts_large_arguments_and_environment_values(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    start_video(tmp_path, runner)
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stage = config["pipelines"]["text"]["stages"][0]
    size_limit = (
        min(32 * os.sysconf("SC_PAGE_SIZE"), os.sysconf("SC_ARG_MAX") // 4)
        if sys.platform == "linux"
        else 96 * 1024
    )
    key = "REEL_TEST_LONG_VALUE"
    argument = "a" * (size_limit - 1)
    value = "v" * (size_limit - len(key) - 2)
    monkeypatch.setenv(key, value)
    stage["command"] = [sys.executable, "large.py", argument]
    stage["uses"] = ["large.py"]
    manifest.write_text(yaml.safe_dump(config))
    (pack / "large.py").write_text(
        """\
import os
import sys
from pathlib import Path

value = os.environ["REEL_TEST_LONG_VALUE"]
argument = sys.argv[1]
assert set(value) == {"v"} and set(argument) == {"a"}
(Path(os.environ["REEL_STAGING"]) / "script.md").write_text(f"{len(argument)}:{len(value)}\\n")
"""
    )

    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 0, result.output
    artifact = channel / "videos/rain/artifacts/write/script.md"
    assert artifact.read_text() == f"{len(argument)}:{len(value)}\n"


def test_finished_stage_releases_the_video_without_stopping_its_background_process(channel, tmp_path):
    pack = channel / "packs/demo"
    (pack / "background.py").write_text(
        """\
import fcntl
from pathlib import Path
from time import sleep

with Path("child.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path("child-ready").touch()
    while not Path("release").exists():
        sleep(0.01)
"""
    )
    (pack / "write.sh").write_text(
        f"""\
{quote(sys.executable)} background.py &
while [ ! -f child-ready ]; do sleep 0.01; done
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
        assert (pack / "child-ready").is_file()
        with (pack / "child.lock").open("a") as lock, pytest.raises(BlockingIOError):
            flock(lock, LOCK_EX | LOCK_NB)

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


def rerun_stage(video, name="write"):
    # Force a check to run again even if the stage fingerprint is unchanged.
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
