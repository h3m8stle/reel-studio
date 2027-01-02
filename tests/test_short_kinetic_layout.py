import base64
import re
import sys

import pytest
from test_science_shorts import add_take, make_short, seed_recording, stub_word_times
from test_short_scenes import decode, select_captions

from reel.cli import main


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS AppKit rasterizer")
@pytest.mark.parametrize(
    ("left", "right", "wrapped"),
    [
        ("i" * 12, "i" * 16 + ".", False),
        ("i" * 18, "W" * 20 + ".", True),
    ],
    ids=["intact-narrow", "wrap-over-26"],
)
def test_kinetic_fits_caption_by_glyph_width(channel, tmp_path, monkeypatch, left, right, wrapped):
    # The asymmetric cue needs a wrap to fit at readable size, but every break
    # outside “ngưng tụ” leaves a row longer than 26 characters.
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
    assert payoff in " ".join((artifacts / "plan/captions.srt").read_text().split())
    style = artifacts / "style"
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    board = (style / "payoff.svg").read_text()
    plates = re.findall(
        r'data-first="(\d+)" data-stop="(\d+)" data-emphasis="ngưng tụ" href="data:image/png;base64,([^"]+)"',
        board,
    )
    assert [(first, stop) for first, stop, _ in plates] == [("63", "65"), ("65", "78")]
    image = tmp_path / "payoff.png"
    image.write_bytes(base64.b64decode(plates[-1][2], validate=True))
    rgb = decode(image, "-vf", "format=rgb24")
    rows = []
    stride = 960 * 3
    for y in range(236):
        stripe = rgb[y * stride : (y + 1) * stride]
        if any(value > 175 for value in stripe[1::3]):
            rows.append(y)
            assert not any(value > 175 for value in stripe[1 : 40 * 3 : 3])
            assert not any(value > 175 for value in stripe[920 * 3 + 1 :: 3])
    assert rows
    assert (max(rows) - min(rows) > 90) == wrapped
