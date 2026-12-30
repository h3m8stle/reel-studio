import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired

import click
import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import start_video
from test_cross_review import maker_stage, reviewer_stage, write_pack

from reel import agents, video
from reel.cli import main


@pytest.fixture
def preflight_channel(channel, tmp_path, monkeypatch):
    pack = channel / "packs/demo"
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    stages = config["pipelines"]["text"]["stages"]
    stages.append(
        {
            "id": "finish",
            "executor": "agent",
            "agent": "codex",
            "model": "test-model",
            "prompt": "finish.md",
            "needs": ["script"],
            "produces": {"final": {"path": "final.md"}},
        }
    )
    (pack / "finish.md").write_text("Finish the video.\n")

    def command(argv, *, env, **_kwargs):
        if argv == ["false"]:
            return 1
        click.echo("First command output")
        (Path(env["REEL_STAGING"]) / "script.md").write_text("Script\n")
        return 0

    monkeypatch.setattr(video, "run_command_process", command)
    runner = CliRunner()

    def prepare(*, gate=False, media=False, exhausted=False, repeated=False):
        if gate:
            stages[0]["gate"] = "script-review"
        if media:
            stages[1]["needs"] = ["brief"]
            stages[0]["produces"]["script"]["media"] = True
            config["checks"] = {
                "duration": {"artifact": "script", "builtin": {"kind": "duration", "min_seconds": 1.0}}
            }
        if exhausted:
            stages[-1]["needs"].append("marker")
            stages.insert(
                1,
                {
                    "id": "stop",
                    "executor": "command",
                    "command": ["false"],
                    "produces": {"marker": {"path": "marker.md"}},
                },
            )
        if repeated:
            stages.append({**stages[-1], "id": "later", "produces": {"later": {"path": "later.md"}}})
        manifest.write_text(yaml.safe_dump(config))
        start_video(tmp_path, runner)
        monkeypatch.setenv("PATH", str(tmp_path))
        return runner

    return prepare


@pytest.mark.parametrize("status", ["missing", "logged-out", "timeout"])
def test_warns_before_first_command_without_changing_dispatch(preflight_channel, monkeypatch, status):
    runner = preflight_channel(repeated=True)
    probes = []

    def login(argv, **options):
        assert argv[-2:] == ["login", "status"], argv
        assert 0 < options["timeout"] <= 10
        assert options["env"]["REEL_IN_STAGE"] == "1"
        assert "OPENAI_API_KEY" not in options["env"]
        probes.append(argv)
        if status == "missing":
            raise FileNotFoundError
        if status == "timeout":
            raise TimeoutExpired(argv, options["timeout"], output=b"FAKE_ACCOUNT@example.test")
        return CompletedProcess(argv, 1, "FAKE_ACCOUNT@example.test FAKE_SECRET\n")

    monkeypatch.setenv("OPENAI_API_KEY", "FAKE_SECRET")
    monkeypatch.setattr(agents, "run", login)
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1, result.output
    warning = next((line for line in result.output.splitlines() if line.startswith("Warning:")), "")
    expected = {"missing": "Install codex", "logged-out": "Run codex login", "timeout": "Timed out"}
    assert expected[status] in warning, result.output
    assert result.stderr.count("Warning:") == 1
    assert result.output.index(warning) < result.output.index("First command output")
    assert "Stage 'finish' failed" in result.output
    assert (Path.cwd() / "videos/rain/artifacts/write/script.md").is_file()
    state_file = Path("videos/rain/state.json")
    state = video.VideoState.load(state_file.parent)
    assert state.stages["finish"].failures == 0
    assert len(probes) == 2  # status only; the second call is the unchanged dispatch check
    assert "FAKE_ACCOUNT" not in result.output + state_file.read_text()
    assert "FAKE_SECRET" not in result.output + state_file.read_text()


def test_missing_ffprobe_warns_before_the_check_runs(preflight_channel, monkeypatch):
    runner = preflight_channel(media=True)

    def missing_agent(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(agents, "run", missing_agent)
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1, result.output
    warnings = [line for line in result.output.splitlines() if line.startswith("Warning:")]
    assert len(warnings) == 2, result.output
    assert sum("ffprobe" in line and "Install" in line for line in warnings) == 1
    assert sum("Codex" in line for line in warnings) == 1
    assert all(result.output.index(line) < result.output.index("First command output") for line in warnings)
    assert "Stage 'write' failed" in result.output


def test_check_and_tick_stopped_at_a_gate_do_not_probe(preflight_channel, monkeypatch):
    runner = preflight_channel(gate=True)

    def unexpected_probe(*_args, **_kwargs):
        pytest.fail("Probed an agent outside runnable work")

    monkeypatch.setattr(agents, "run", unexpected_probe)
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
    assert "configuration and pipelines are valid" in checked.output
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 0, first.output
    assert "First command output" in first.output
    idle = runner.invoke(main, ["tick", "rain"])
    for result in (first, idle):
        assert result.exit_code == 0, result.output
        assert "Waiting for gate 'script-review'" in result.output
        assert "Warning:" not in result.output
    assert "First command output" not in idle.output


def test_exhausted_stage_cuts_off_lookahead(preflight_channel, monkeypatch):
    runner = preflight_channel(exhausted=True)
    Path("channel.yaml").write_text("max_retries: 0\n")

    def missing_agent(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(agents, "run", missing_agent)
    first = runner.invoke(main, ["tick", "rain"])
    assert first.exit_code == 1, first.output
    assert "Stage 'stop' failed" in first.output
    (Path("videos/rain") / "brief.md").write_text("Changed brief\n")

    def unexpected_probe(*_args, **_kwargs):
        pytest.fail("Probed beyond an exhausted stage")

    monkeypatch.setattr(agents, "run", unexpected_probe)
    again = runner.invoke(main, ["tick", "rain"])
    assert again.exit_code == 1, again.output
    assert "First command output" in again.output
    assert "Stage 'stop' retries exhausted" in again.output
    assert "Warning:" not in again.output


def test_preflight_aggregates_real_adapter_warnings_without_leaking_diagnostics(
    channel, tmp_path, monkeypatch
):
    pack = channel / "packs/demo"
    (pack / "write.md").write_text("Write text.\n")
    base = {**maker_stage(), "gate": None, "review": None}
    stages = [
        {"id": "first", "executor": "command", "command": ["false"], "produces": {"first": {"path": "x"}}},
        {**base, "agent": "claude", "needs": ["first"]},
        {**base, "id": "later", "agent": "agy", "needs": ["script"], "produces": {"later": {"path": "x"}}},
    ]
    write_pack(channel, stages)
    runner = CliRunner()
    start_video(tmp_path, runner)
    calls = []

    def status(argv, **options):
        calls.append(argv[0])
        assert options["env"]["REEL_IN_STAGE"] == "1"
        own_key = "ANTHROPIC_API_KEY" if argv[0] == "claude" else "GEMINI_API_KEY"
        assert own_key not in options["env"]
        assert 0 < options["timeout"] <= 10
        assert options["shell"] is False
        if argv[0] == "claude":
            assert argv[-3:] == ["auth", "status", "--json"]
            return CompletedProcess(argv, 1, '{"loggedIn":false,"email":"private@example.invalid"}')
        assert argv[-2:] == ["login", "--status"]
        raise PermissionError(13, "Permission denied", "/private/FAKE_SECRET/agy")

    def command(*_args, **_kwargs):
        click.echo("First command output")
        return 1

    monkeypatch.setenv("ANTHROPIC_API_KEY", "FAKE_SECRET")
    monkeypatch.setenv("GEMINI_API_KEY", "FAKE_SECRET")
    monkeypatch.setattr(agents, "run", status)
    monkeypatch.setattr(video, "run_command_process", command)
    result = runner.invoke(main, ["tick", "rain"])

    assert result.exit_code == 1, result.output
    assert calls == ["claude", "agy"]
    warnings = result.stderr.splitlines()
    assert warnings[0].startswith("Warning: Claude Code requires")
    assert warnings[1].startswith("Warning: Cannot launch agy")
    assert all(
        result.output.index(line) < result.output.index("First command output") for line in warnings[:2]
    )
    assert "private@example.invalid" not in result.output
    assert "FAKE_SECRET" not in result.output


@pytest.mark.parametrize("gate", [False, True])
def test_preflight_crosses_completed_runtime_foreach_and_passes_its_collection(
    channel, tmp_path, monkeypatch, gate
):
    pack = channel / "packs/demo"
    (pack / "runtime_identity.py").write_text("raise RuntimeError('Never run channel code as a probe')\n")
    (pack / "write.md").write_text("Write the final text.\n")
    seed = {"id": "seed", "executor": "command", "command": ["seed"], "produces": {"scenes": {"path": "x"}}}
    first = {
        "id": "first",
        "executor": "command",
        "command": ["first"],
        "needs": ["brief"],
        "produces": {"first": {"path": "x"}},
    }
    foreach = {
        "id": "render",
        "executor": "command",
        "command": ["render"],
        "uses": ["runtime_identity.py"],
        "foreach": {"artifact": "scenes", "format": "yaml"},
        "produces": {"clip": {"path": "x"}},
        "gate": "scenes" if gate else None,
    }
    # The collection consumer itself does not need the changing brief, so
    # lookahead must preserve the completed collection to evaluate its inputs.
    finish = {
        **maker_stage(),
        "id": "finish",
        "gate": None,
        "review": None,
        "needs": [],
        "needs_collections": ["clip"],
    }
    write_pack(channel, [seed, first, foreach, finish])

    def command(argv, *, env, **_kwargs):
        if argv == ["first"]:
            click.echo("First command output")
        text = "- {id: opening, data: {text: opening}}\n" if argv == ["seed"] else "ok\n"
        (Path(env["REEL_STAGING"]) / "x").write_text(text)
        return 0

    def status(argv, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(video, "run_command_process", command)
    monkeypatch.setattr(agents, "run", status)
    runner = CliRunner()
    start_video(tmp_path, runner)
    initial = runner.invoke(main, ["tick", "rain"])
    if gate:
        assert initial.exit_code == 0, initial.output
        shown = runner.invoke(main, ["gate", "show", "rain", "scenes"])
        revision = next(
            line.removeprefix("Revision: ")
            for line in shown.output.splitlines()
            if line.startswith("Revision: ")
        )
        approved = runner.invoke(main, ["approve", "rain", "scenes", revision])
        assert approved.exit_code == 0, approved.output
    else:
        assert "Stage 'finish' failed" in initial.output
    Path("videos/rain/brief.md").write_text("Changed brief\n")

    result = runner.invoke(main, ["tick", "rain"])

    assert "Stage 'finish' failed" in result.output
    assert "Warning: Codex CLI is unavailable" in result.output
    assert result.output.index("Warning: Codex") < result.output.index("First command output")
    assert "render[" not in result.output


def test_foreach_can_trigger_preflight_and_completed_tick_is_idle(channel, tmp_path, monkeypatch):
    pack = channel / "packs/demo"
    (pack / "write.md").write_text("Write the final text.\n")
    seed = {"id": "seed", "executor": "command", "command": ["seed"], "produces": {"scenes": {"path": "x"}}}
    foreach = {
        "id": "render",
        "executor": "command",
        "command": ["render"],
        "foreach": {"artifact": "scenes", "format": "yaml"},
        "produces": {"clip": {"path": "x"}},
    }
    finish = {
        **maker_stage(),
        "id": "finish",
        "gate": None,
        "review": None,
        "needs": [],
        "needs_collections": ["clip"],
    }
    write_pack(channel, [seed, foreach, finish])

    def command(argv, *, env, **_kwargs):
        if argv == ["seed"]:
            text = "- {id: opening, data: {text: opening}}\n"
        else:
            click.echo("First item output")
            if not ready:
                return 1
            text = json.loads(Path(env["REEL_ITEM"]).read_text())["id"]
        (Path(env["REEL_STAGING"]) / "x").write_text(text)
        return 0

    def status(argv, **_kwargs):
        nonlocal login_calls
        assert not idle
        login_calls += 1
        if not ready or login_calls == 1:
            raise FileNotFoundError
        return CompletedProcess(argv, 0, "Logged in using ChatGPT\n")

    def execute(_argv, _prompt, work, *_args):
        (work / "script.md").write_text("Complete.\n")
        return 0

    monkeypatch.setattr(video, "run_command_process", command)
    monkeypatch.setattr(agents, "run", status)
    monkeypatch.setattr(agents, "run_agent_process", execute)
    runner = CliRunner()
    start_video(tmp_path, runner)
    ready, idle, login_calls = False, False, 0
    failed = runner.invoke(main, ["tick", "rain"])
    assert "render[opening]: failed" in failed.output
    ready, login_calls = True, 0
    resumed = runner.invoke(main, ["tick", "rain"])
    assert resumed.exit_code == 0, resumed.output
    assert resumed.stderr.count("Warning:") == 1
    assert resumed.output.index("Warning: Codex") < resumed.output.index("First item output")

    idle = True
    completed = runner.invoke(main, ["tick", "rain"])
    assert completed.exit_code == 0, completed.output
    assert completed.stderr == ""
    assert "First item output" not in completed.output


@pytest.mark.parametrize("resume", [False, True])
def test_preflight_scans_the_full_video_review_chain_but_stops_at_its_gate(
    channel, tmp_path, monkeypatch, resume
):
    pack = channel / "packs/demo"
    for name in ("write.md", "review.md", "rubric.md"):
        (pack / name).write_text("Review the evidence.\n")
    (pack / "severities.yaml").write_text("severities:\n  wrong-frame: major\n")
    maker = {
        "id": "final",
        "executor": "command",
        "command": ["final"],
        "gate": "g3",
        "review": ["extract", "prepare", "check-script"],
        "produces": {"final": {"path": "x", "media": True}},
    }
    extract = {
        "id": "extract",
        "executor": "command",
        "command": ["extract"],
        "needs": ["final"],
        "produces": {"raw": {"path": "x"}},
    }
    evidence = {
        "id": "prepare",
        "executor": "command",
        "command": ["prepare"],
        "needs": ["raw"],
        "produces": {"evidence": {"path": "x", "media": True}},
    }
    reviewer = reviewer_stage()
    reviewer["needs"] = ["evidence"]
    reviewer["rubric"]["targets"] = ["final"]
    after = {
        **maker_stage(),
        "id": "after",
        "agent": "agy",
        "gate": None,
        "review": None,
        "needs": ["brief"],
        "produces": {"after": {"path": "x"}},
    }
    write_pack(channel, [maker, extract, evidence, reviewer, after])
    runner = CliRunner()
    start_video(tmp_path, runner)
    monkeypatch.setenv("PATH", str(tmp_path))
    commands = []

    def command(argv, *, env, **_kwargs):
        [name] = argv
        commands.append(name)
        click.echo(f"Command output: {name}")
        if name == "extract":
            return 1
        (Path(env["REEL_STAGING"]) / "x").write_text("Fake final\n")
        return 0

    def status(argv, **_kwargs):
        assert argv[0] == "codex", "Agent is after the review gate"
        raise FileNotFoundError

    monkeypatch.setattr(video, "run_command_process", command)
    monkeypatch.setattr(agents, "run", status)
    if resume:
        started = runner.invoke(main, ["tick", "rain"])
        assert "Stage 'extract' failed" in started.output
        assert commands == ["final", "extract"]
        commands.clear()
        # Older review records did not record a failed attempt's fingerprint.
        # Dispatch lets that reviewer try the now-known inputs without its old retry debt.
        state_file = Path("videos/rain/state.json")
        state = json.loads(state_file.read_text())
        state["stages"]["check-script"].update(status="failed", failures=3, error="Legacy review failed")
        state_file.write_text(json.dumps(state))

    tick = runner.invoke(main, ["tick", "rain"])

    assert "Stage 'extract' failed" in tick.output
    assert commands == (["extract"] if resume else ["final", "extract"])
    assert tick.stderr.count("Warning:") == 1
    assert tick.output.index("Warning: Codex") < tick.output.index("Command output:")
