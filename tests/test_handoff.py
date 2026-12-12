from hashlib import sha256
from json import loads

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import declare_check, start_video
from test_media import approve, configure_media, invoke

from reel.cli import main


def use_final_gate(channel):
    manifest = configure_media(channel)
    pack = yaml.safe_load(manifest.read_text())
    stages = pack["pipelines"]["text"]["stages"]
    stages[-1]["gate"] = "g3"
    manifest.write_text(yaml.safe_dump(pack))
    return manifest, pack, stages


def test_handoff_records_only_the_current_approved_final(channel, tmp_path, monkeypatch):
    use_final_gate(channel)
    runner = CliRunner()
    start_video(tmp_path, runner)
    video = channel / "videos/rain"
    state_path = video / "state.json"
    final = video / "artifacts/finish/final.mp4"
    invoke(runner, "tick", "rain")
    approve(runner, "voice-review")
    invoke(runner, "tick", "rain")

    def refuse(message):
        before = state_path.read_bytes()
        result = runner.invoke(main, ["handoff", "rain"])
        assert result.exit_code == 1, result.output
        assert message in result.output
        assert state_path.read_bytes() == before

    refuse("approved G3")
    approve(runner, "g3")
    original = final.read_bytes()
    final.unlink()
    refuse("missing")
    final.write_bytes(b"another final\n")
    refuse("approved G3")
    final.write_bytes(original)
    with monkeypatch.context() as stage:
        stage.setenv("REEL_IN_STAGE", "1")
        refuse("inside a Reel stage")

    # Handoff does not run a newly declared blocking check on an approved final.
    declare_check(channel, "channel.yaml", "new-final-check", "final", ["false"])
    invoke(runner, "handoff", "rain")
    saved = state_path.read_bytes()
    state = loads(saved)
    receipt = state["handoff"]
    assert receipt["g1_revision"] == state["g1_revision"]
    assert receipt["g3_revision"] == state["gates"]["g3"]["approved_revision"]
    assert receipt["artifact"] == "final"
    assert receipt["path"] == "artifacts/finish/final.mp4"
    assert receipt["sha256"] == sha256(original).hexdigest()
    invoke(runner, "handoff", "rain")
    assert state_path.read_bytes() == saved
    final.write_bytes(b"another final\n")
    refuse("approved G3")


@pytest.mark.parametrize("invalid", ["missing-g3", "nonterminal-g3", "multiple-media"])
def test_handoff_refuses_an_ambiguous_final(channel, tmp_path, invalid):
    manifest, pack, stages = use_final_gate(channel)
    if invalid == "missing-g3":
        stages[-1]["gate"] = "final-review"
    elif invalid == "nonterminal-g3":
        stages.append(
            {
                "id": "later",
                "executor": "command",
                "command": ["sh", "-c", 'echo later > "$REEL_STAGING/later.txt"'],
                "needs": ["final"],
                "produces": {"later": {"path": "later.txt"}},
            }
        )
    else:
        stages[-1]["produces"]["second"] = {"path": "second.mp4", "media": True}
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    start_video(tmp_path, runner)
    result = runner.invoke(main, ["handoff", "rain"])
    assert result.exit_code == 1, result.output
    assert "terminal g3" in result.output
    assert "handoff" not in loads((channel / "videos/rain/state.json").read_bytes())
