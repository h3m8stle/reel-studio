import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from reel import gates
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

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert gate.exit_code == 0, gate.output
    assert "g2 (script): waiting" in gate.output
    assert SCRIPT.strip() in gate.output
    paths_only = runner.invoke(main, ["gate", "show", "cold-glass", "--no-content"])
    assert paths_only.exit_code == 0, paths_only.output
    assert "artifacts/script/script.md" in paths_only.output
    assert SCRIPT.strip() not in paths_only.output
    assert "Cross-review: clear" in gate.output
    assert (channel / "videos/cold-glass/artifacts/review-script/review.json").is_file()


def test_gate_show_preserves_spaces_and_escapes_control_characters(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.replace("cold glass", "cold\u00a0glass\x1b[31m")
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert gate.exit_code == 0, gate.output
    assert "cold\u00a0glass\\x1b[31m" in gate.output
    assert "\x1b" not in gate.output


def test_gate_show_can_display_a_long_verified_script(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.rstrip() + " " + "Long source note. " * 2048 + "End of note.\n"
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0

    preview = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert preview.exit_code == 0, preview.output
    assert "exceeds 32 KiB" in preview.output
    assert "--full-content" in preview.output
    assert "End of note." not in preview.output

    full = runner.invoke(main, ["gate", "show", "cold-glass", "--full-content"])
    assert full.exit_code == 0, full.output
    assert adapter.script in full.output
    revision_line = next(line for line in preview.output.splitlines() if line.startswith("Revision: "))
    assert revision_line in full.output


def test_gate_show_reports_revision_when_a_hard_link_prevents_preview(channel, short_video):
    runner, _ = short_video
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0
    script = channel / "videos/cold-glass/artifacts/script/script.md"
    script.with_name("script-link.md").hardlink_to(script)

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    assert gate.exit_code == 0, gate.output
    assert "g2 (script): waiting" in gate.output
    assert "must be an independent file" in gate.output
    assert SCRIPT.strip() not in gate.output
    paths_only = runner.invoke(main, ["gate", "show", "cold-glass", "--no-content"])
    revision_line = next(line for line in paths_only.output.splitlines() if line.startswith("Revision: "))
    assert revision_line in gate.output


def test_gate_show_withholds_full_content_when_the_script_changes_during_read(short_video, monkeypatch):
    runner, _ = short_video
    assert runner.invoke(main, ["tick", "cold-glass"]).exit_code == 0
    paths_only = runner.invoke(main, ["gate", "show", "cold-glass", "--no-content"])
    revision_line = next(line for line in paths_only.output.splitlines() if line.startswith("Revision: "))
    open_artifact = gates.open_artifact_nofollow

    def open_changed_script(root, relative):
        (root / relative).write_text("Changed since inspection.\n" * 2048)
        return open_artifact(root, relative)

    monkeypatch.setattr(gates, "open_artifact_nofollow", open_changed_script)
    full = runner.invoke(main, ["gate", "show", "cold-glass", "--full-content"])
    assert full.exit_code == 0, full.output
    assert revision_line in full.output
    assert "Artifact changed while reading the gate" in full.output
    assert "Changed since inspection." not in full.output


@pytest.mark.parametrize(
    ("script", "error"),
    [
        (SCRIPT.replace("[C1]\n\n", "[C1]\nA second claim. [C1]\n\n"), "Repeated narration claim IDs: C1."),
        (SCRIPT.replace("example.org", "example.org:abc"), "Source for C1 has an invalid HTTP(S) URL."),
        (SCRIPT.replace("example.org", "example.org:65536"), "Source for C1 has an invalid HTTP(S) URL."),
        (
            SCRIPT.replace("[C1]\n\n", "[C1]\nIt condenses 100 grams of water per second.\n\n"),
            "Numeric claim without a claim ID on narration line 2.",
        ),
        (
            SCRIPT.replace("[C1]\n\n", "[C1] It condenses 100 grams of water per second.\n\n"),
            "Numeric claim without a claim ID on narration line 1.",
        ),
        (
            SCRIPT.replace("[C1]\n\n", "It forms 100 droplets. The glass feels cold. [C1]\n\n"),
            "Numeric claim without a claim ID on narration line 1.",
        ),
    ],
)
def test_science_short_rejects_invalid_citations_before_promoting(channel, short_video, script, error):
    runner, adapter = short_video
    adapter.script = script

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 1, tick.output
    assert error in tick.output
    assert not (channel / "videos/cold-glass/artifacts/script/script.md").exists()


def test_science_short_accepts_a_marked_decimal_claim(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT.replace(
        "A cold glass can collect water from the air.", "The glass collected 0.5 mL."
    )

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output


def test_science_short_allows_more_than_one_source_for_a_claim(short_video):
    runner, adapter = short_video
    adapter.script = SCRIPT + "- [C1] [Water vapor](https://example.org/vapor) — Water cycle section\n"

    tick = runner.invoke(main, ["tick", "cold-glass"])
    assert tick.exit_code == 0, tick.output
    assert "Waiting for gate 'g2'" in tick.output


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


@pytest.mark.parametrize(
    ("edited_script", "error"),
    [
        (SCRIPT.replace("[C1]\n\n## Sources", "[C1] [C2]\n\n## Sources"), "Missing sources for C2."),
        (
            SCRIPT.replace("[C1]\n\n", "[C1]\nIt condenses 100 grams of water per second.\n\n"),
            "Numeric claim without a claim ID on narration line 2.",
        ),
    ],
)
def test_science_short_rechecks_citations_when_the_owner_edits_the_script(
    channel, short_video, edited_script, error
):
    runner, adapter = short_video
    first_tick = runner.invoke(main, ["tick", "cold-glass"])
    assert first_tick.exit_code == 0, first_tick.output

    adapter.script = edited_script
    (channel / "videos/cold-glass/artifacts/script/script.md").write_text(adapter.script)
    reviewed = runner.invoke(main, ["tick", "cold-glass"])
    assert reviewed.exit_code == 0, reviewed.output
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script", "review-script"]

    gate = runner.invoke(main, ["gate", "show", "cold-glass"])
    revision = next(
        line.removeprefix("Revision: ") for line in gate.output.splitlines() if line.startswith("Revision: ")
    )
    approve = runner.invoke(main, ["approve", "cold-glass", "g2", revision])
    assert approve.exit_code == 1, approve.output
    assert error in approve.output
    assert "g2 (script): waiting" in runner.invoke(main, ["gate", "show", "cold-glass"]).output
