import base64
import re
import sys

import pytest
from test_science_shorts import add_take, make_short, seed_recording, stub_word_times
from test_short_scenes import select_captions

from reel.cli import main


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS AppKit rasterizer")
@pytest.mark.parametrize(("letter", "fits"), [("i", True), ("W", False)], ids=["fits", "too-wide"])
def test_kinetic_measures_intact_caption_without_legal_break(channel, tmp_path, monkeypatch, letter, fits):
    # Equal character counts and a single candidate break, inside the protected
    # emphasis. Narrow glyphs fit intact; wide glyphs still fail at minimum size.
    left, right = letter * 18, letter * 20 + "."
    payoff = f"{left} ngưng tụ {right}"
    narration = f"Vì sao ướt? Hơi lạnh đi. {payoff}"
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False)
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path)
    stub_word_times(
        tmp_path, monkeypatch, [[word, i * 300, i * 300 + 200] for i, word in enumerate(narration.split())]
    )
    select_captions(video, "kinetic")

    result = runner.invoke(main, ["tick", video.name])
    artifacts = video / "artifacts"
    assert f"{left} ngưng\ntụ {right}" in (artifacts / "plan/captions.srt").read_text()
    style = artifacts / "style"
    if not fits:
        assert result.exit_code == 1, result.output
        assert f"Kinetic caption cannot fit the phone-safe area: {payoff}" in result.output
        assert not style.exists()
        return

    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    board = (style / "payoff.svg").read_text()
    plates = re.findall(
        r'data-first="(\d+)" data-stop="(\d+)" data-emphasis="ngưng tụ" href="data:image/png;base64,([^"]+)"',
        board,
    )
    assert [(first, stop) for first, stop, _ in plates] == [("63", "65"), ("65", "78")]
    assert all(base64.b64decode(png, validate=True).startswith(b"\x89PNG\r\n\x1a\n") for _, _, png in plates)
