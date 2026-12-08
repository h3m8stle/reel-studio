import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from reel.agents import AGENT_ADAPTERS
from reel.cli import main

SCRIPT = """\
## Narration
A cold glass can collect water from the air. [C1]

## Sources
- [C1] [Condensation](https://example.org/condensation) — Cold glass section
"""


class ShortAdapter:
    def __init__(self):
        self.calls = []
        self.script = SCRIPT

    def run(self, model, prompt, work, log, lock_fd):
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        stage = context["stage"]
        self.calls.append((stage, model))
        match stage:
            case "sources":
                (work / "research.md").write_text("Research: https://example.org/condensation\n")
            case "script":
                assert "example.org" in Path(context["inputs"]["research"]).read_text()
                (work / "script.md").write_text(self.script)
            case "review-script":
                assert Path(context["inputs"]["script"]).read_text() == self.script
                (work / "review.json").write_text('{"defects": []}\n')
            case _:
                raise AssertionError(f"Unexpected stage: {stage}")
        return 0


@pytest.fixture
def short_video(channel, tmp_path, monkeypatch):
    runner = CliRunner()
    adapter = ShortAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)

    brief = tmp_path / "brief.md"
    brief.write_text("Why does a cold glass get wet on the outside?\n")
    for args in (
        ["pack", "add", "science-shorts"],
        ["check"],
        ["new", "cold-glass", "--pipeline", "science-shorts.short", "--brief", str(brief)],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
    return runner, adapter


def test_science_short_stops_at_g2_with_a_sourced_script_and_independent_review(channel, short_video):
    runner, adapter = short_video

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script"]
    assert adapter.calls[1][1] != adapter.calls[2][1]

    gate = runner.invoke(main, ["gate", "show", "cold-glass", "--content"])
    assert gate.exit_code == 0, gate.output
    assert "g2 (script): waiting" in gate.output
    assert SCRIPT.strip() in gate.output
    assert "Cross-review: clear" in gate.output
    assert (channel / "videos/cold-glass/artifacts/review-script/review.json").is_file()


def test_science_short_requires_a_source_for_each_claim_before_promoting_the_script(channel, short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.replace("[C1]\n\n## Sources", "[C1] [C2]\n\n## Sources")

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 1, tick.output
    assert "Missing sources for C2." in tick.output
    assert not (channel / "videos/cold-glass/artifacts/script/script.md").exists()
    assert runner.invoke(main, ["gate", "show", "cold-glass"]).exit_code == 1
    assert [stage for stage, _ in adapter.calls] == ["sources", "script"]

    adapter.script = SCRIPT
    retry = runner.invoke(main, ["tick", "cold-glass"])
    assert retry.exit_code == 0, retry.output
    assert "Waiting for gate 'g2'" in retry.output
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "script", "review-script"]
