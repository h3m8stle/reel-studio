from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired

import click
import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import start_video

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
