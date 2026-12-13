import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_science_shorts import NARRATION, ShortAdapter, add_take, seed_recording, stub_word_times

from reel.agents import AGENT_ADAPTERS
from reel.artifacts import Promotion
from reel.cli import main
from reel.video import show_gate

SCENE_STAGES = """
      - id: prepare-scenes
        executor: command
        command: [python3, -B, scenes.py, prepare]
        uses: [scenes.py, style.py, voice.py]
        params: [recording_sha256]
        needs: [hook, mechanism, payoff, art, beats, voice, subtitles, scene-list, alignment, script]
        produces:
          drawing-list: {path: briefs.json}
          timing: {path: timing.json}
          samples: {path: samples.json}
          scene-script: {path: context.md}
      - id: draw
        executor: agent
        agent: codex
        model: gpt-6.2-sol
        prompt: draw.md
        needs: [samples, scene-script]
        params: [art_direction]
        foreach: {artifact: drawing-list, format: json}
        produces:
          drawing: {path: drawing.json}
      - id: collect-scenes
        executor: command
        command: [python3, -B, scenes.py, collect]
        uses: [scenes.py, style.py, voice.py]
        needs: [timing]
        needs_collections: [drawing]
        produces:
          render-list: {path: render.json}
      - id: render
        executor: command
        command: [python3, -B, render.py]
        uses: [render.py, raster.js, scenes.py, style.py, voice.py]
        foreach: {artifact: render-list, format: json}
        produces:
          clip: {path: clip.mp4, media: true}
"""
DRAW_CHECK = """
  scene-drawing:
    artifact: drawing
    command: [python3, -B, scenes.py, check]
    uses: [scenes.py, style.py, voice.py]
"""


class SceneAdapter(ShortAdapter):
    bad_drawing = None

    def __init__(self):
        super().__init__()
        self.drawn = []

    def run(self, model, prompt, work, log, lock_fd):
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        if context["stage"] != "draw":
            return super().run(model, prompt, work, log, lock_fd)
        assert json.loads(Path(context["inputs"]["samples"]).read_bytes()) == self.art
        assert Path(context["inputs"]["scene-script"]).read_text() == self.script
        item = json.loads(Path(context["item"]).read_bytes())
        self.drawn.append(item["id"])
        color = {"Vì": "#ff0000", "Hơi": "#00ff00", "Nước": "#0000ff"}[item["data"]["caption"].split()[0]]
        layers = [[color, "M 100 100 Q 500 0 900 100 L 900 900 C 700 950 300 950 100 900 Z"]]
        if item["id"] == "scene-002" and self.bad_drawing:
            layers = self.bad_drawing
        (work / "drawing.json").write_text(json.dumps(layers))
        return 0


def invoke(*args, success=True):
    result = CliRunner().invoke(main, args)
    assert (result.exit_code == 0) == success, (result.output, result.exception)
    return result.output


@pytest.fixture
def scenes(channel, tmp_path, monkeypatch):
    adapter = SceneAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    invoke("pack", "add", "science-shorts")
    pack = channel / "packs/science-shorts"
    if sys.platform != "darwin":
        # Replace only the AppKit process; encode and verify real H.264 on Linux too.
        raster = tmp_path / "osascript"
        raster.write_text(
            "#!/bin/sh\nset -e\n"
            "ffmpeg -v error -f lavfi -i color=blue:s=1080x1920 -frames:v 1 -threads 1 off.png\n"
            "cp off.png on.png\n"
        )
        raster.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    manifest = pack / "pack.yaml"
    prefix, checks = manifest.read_text().split("\nchecks:\n")
    manifest.write_text(prefix + SCENE_STAGES + "\nchecks:\n" + checks + DRAW_CHECK)
    brief = tmp_path / "brief.md"
    brief.write_text("Why is the glass wet?")
    invoke("check")
    invoke("new", "cold-glass", "--pipeline", "science-shorts.short", "--brief", str(brief))
    _, _, video, _ = seed_recording(channel, CliRunner(), adapter, tmp_path, monkeypatch, f"{NARRATION} [C1]")
    add_take(video, tmp_path)
    words = [[word, 105 + i * 301, 300 + i * 301] for i, word in enumerate(NARRATION.split())]
    stub_word_times(tmp_path, monkeypatch, words)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert not adapter.drawn
    assert not (video / "artifacts/prepare-scenes").exists()
    return video, adapter, pack


def approve_style(video):
    revision = show_gate(video.parents[1], video.name, "style").revision
    invoke("approve", video.name, "style", revision)


@pytest.mark.parametrize("shape", ["M 0 0" + " L 1 1" * 700 + " Z", "M 0 0 L 1 1 Z; run()"])
def test_repair_only_invalid_drawing_before_collecting_in_plan_order(scenes, shape):
    video, adapter, _ = scenes
    approve_style(video)
    adapter.bad_drawing = [["#ff0000", shape]]
    assert "draw[scene-002]" in invoke("tick", video.name, success=False)
    assert not (video / "artifacts/draw/items/scene-002/drawing.json").exists()
    adapter.bad_drawing = None
    invoke("tick", video.name, "--retry-item", "draw[scene-002]")
    assert adapter.drawn == ["scene-001", "scene-002", "scene-002", "scene-003"]
    items = json.loads((video / "artifacts/collect-scenes/render.json").read_bytes())
    assert [item["data"]["layers"][0][0] for item in items] == ["#ff0000", "#00ff00", "#0000ff"]
    assert sum(item["data"]["frames"] for item in items) == 180


def clip(video, number):
    return video / f"artifacts/render/items/scene-{number:03}/clip.mp4"


def decode(path, *filters):
    return subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), *filters, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        shell=False,
        cwd=path.parent,
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("caption", "  ", "caption"),
        ("caption", 42, "caption"),
        ("caption", "Nước\n ", "caption"),
        ("caption", "Nước\tđá", "caption"),
        ("caption", "Nước\u0085đá", "caption"),
        ("layers", [], "1–160"),
        ("layers", [["#ff0000", "M 0 0 L 10 10 Z"]] * 161, "1–160"),
        ("layers", [["#zzzzzz", "M 0 0 L 10 10 Z"]], "#RRGGBB"),
        ("layers", [["#ff0000", "M 0 0 L 10 10"]], "close"),
        ("layers", [["#ff0000", "M 0 0" + " L 1 1" * 700 + " Z"]], "4096"),
        ("duplicate", None, "Duplicate key"),
    ],
)
def test_invalid_render_item_never_reaches_raster(channel, tmp_path, monkeypatch, field, value, message):
    invoke("pack", "add", "science-shorts")
    pack = channel / "packs/science-shorts"
    data = {
        "caption": "Nước",
        "palette": "hook",
        "frames": 3,
        "on": 0,
        "off": 3,
        "layers": [["#abcdef", "M 0 0 L 10 10 Z"]],
    }
    if field == "duplicate":
        payload = '{"caption":"other",' + json.dumps(data)[1:]
    else:
        data[field] = value
        payload = json.dumps(data)
    item = tmp_path / "item.json"
    item.write_text('{"id":"scene-001","data":' + payload + "}")
    staging = tmp_path / "staging"
    staging.mkdir()
    raster = tmp_path / "osascript"
    raster.write_text('#!/bin/sh\ntouch "$REEL_STAGING/raster-called"\nexit 1\n')
    raster.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("REEL_ITEM", str(item))
    monkeypatch.setenv("REEL_STAGING", str(staging))
    result = subprocess.run(
        [sys.executable, "-B", "render.py"], cwd=pack, shell=False, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert message in result.stderr
    assert not (staging / "raster-called").exists()
    assert not (staging / "clip.mp4").exists()


def test_invalid_collected_layer_fails_without_clip_promotion(scenes):
    video, _, pack = scenes
    # Simulate a faulty collector handing the renderer invalid data after the drawing check.
    with (pack / "scenes.py").open("a") as script:
        script.write(
            "\nif __name__ == '__main__' and sys.argv[1:] == ['collect']:\n"
            "    output = Path(os.environ['REEL_STAGING'], 'render.json')\n"
            "    items = json.loads(output.read_bytes())\n"
            "    items[0]['data']['layers'] = []\n"
            "    output.write_bytes(compact(items))\n"
        )
    approve_style(video)
    error = invoke("tick", video.name, success=False)
    assert "render[scene-001]" in error
    assert "1–160" in error
    assert not clip(video, 1).exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS AppKit rasterizer")
def test_native_clips_show_vietnamese_only_during_each_absolute_cue(scenes):
    video, _, _ = scenes
    approve_style(video)
    invoke("tick", video.name)
    # Cuts at 1911, 4018, 6000 ms. Speech starts at 105 ms and ends at 1805, 3912, 5417 ms.
    for number, (count, on, off) in enumerate([(58, 4, 55), (63, 0, 60), (59, 0, 42)], 1):
        path = clip(video, number)
        pixels = decode(path, "-vf", "crop=2:2:540:790")
        assert len(pixels) == count * 12
        assert min(pixels[number - 1 :: 3]) > 230
        assert max(pixels[number % 3 :: 3]) < 25
        # Count white glyph pixels independently of the dark caption plate.
        crop = decode(path, "-vf", "crop=960:236:60:1380,scale=480:118,format=gray")
        size = 480 * 118 * 3
        visible = [max(crop[i : i + size]) > 220 for i in range(0, len(crop), size)]
        assert visible == [on <= i < off for i in range(count)]
    # A missing accent must change the decoded glyphs, not just the source string.
    item = json.loads((video / "artifacts/collect-scenes/render.json").read_bytes())[0]
    directory = video / "control"
    directory.mkdir()
    item["data"]["sky"] = ["#2542bf", "#40d8ff"]
    raster = video.parents[1] / "packs/science-shorts/raster.js"
    crop = ["-vf", "crop=800:110:140:1444,format=gray", "-frames:v", "1"]
    actual = decode(clip(video, 1), "-ss", "0.5", *crop)
    differences = []
    for text in ("Vì sao ly lạnh bị ướt?", "Vi sao ly lanh bi uot?"):
        item["data"]["caption"] = text
        (directory / "scene.json").write_text(json.dumps(item["data"]))
        subprocess.run(["osascript", "-l", "JavaScript", str(raster)], cwd=directory, check=True, shell=False)
        reference = decode(directory / "on.png", *crop)
        differences.append(sum(abs(a - b) for a, b in zip(actual, reference, strict=True)))
    assert differences[0] * 2 < differences[1]


def test_approved_edited_svg_must_be_regenerated_before_drawing(scenes, tmp_path):
    video, adapter, _ = scenes
    board = video / "artifacts/style/hook.svg"
    board.write_text(board.read_text().replace("#ffcc55", "#ccff55"))
    approve_style(video)
    assert "prepare-scenes" in invoke("tick", video.name, success=False)
    assert not adapter.drawn
    board.rename(tmp_path / "edited.svg")
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert not adapter.drawn
    approve_style(video)
    invoke("tick", video.name)
    assert clip(video, 3).is_file()


def test_draw_uses_verified_samples_if_original_changes_after_preparation(scenes, monkeypatch):
    video, adapter, _ = scenes
    approve_style(video)
    install = Promotion.install
    original = video / "artifacts/illustrate/art.json"

    def replace_art(promotion, candidate):
        install(promotion, candidate)
        if promotion.stage_id == "prepare-scenes":
            original.write_text(original.read_text().replace("#ffcc55", "#ffffff"))

    monkeypatch.setattr(Promotion, "install", replace_art)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("PYTHONUTF8", "0")
    invoke("tick", video.name)
    assert "#ffffff" in original.read_text()
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]


@pytest.fixture
def attempts(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    wrapper = tmp_path / "ffmpeg"
    log = tmp_path / "encodes"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        f"args = [{ffmpeg!r}, *sys.argv[1:]]\n"
        "if args[-1] != 'clip.mp4': os.execv(args[0], args)\n"
        "color = json.loads(Path('scene.json').read_bytes())['layers'][0][0]\n"
        f"with Path({str(log)!r}).open('a') as stream: print(color, file=stream)\n"
        "subprocess.run(args, check=True, shell=False)\n"
        "if color == '#00ff00' and os.getenv('CORRUPT_SECOND'):\n"
        "    clip = Path('clip.mp4')\n"
        "    data = bytearray(clip.read_bytes())\n"
        "    start = data.index(b'mdat') + 4\n"
        "    data[start:start+512] = bytes(512)\n"
        "    clip.write_bytes(data)\n"
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return log


@pytest.mark.parametrize("fault", ["corruption", "interruption"])
def test_second_clip_recovers_without_repeating_first(scenes, attempts, fault, monkeypatch):
    video, adapter, _ = scenes
    approve_style(video)
    if fault == "corruption":
        (video.parents[1] / "channel.yaml").write_text("max_retries: 0\n")
        monkeypatch.setenv("CORRUPT_SECOND", "1")
        assert "render[scene-002]" in invoke("tick", video.name, success=False)
        assert "retries exhausted" in invoke("tick", video.name, success=False)
        monkeypatch.delenv("CORRUPT_SECOND")
        retry = ["--retry-item", "render[scene-002]"]
    else:
        install = Promotion.install

        def interrupt(promotion, candidate):
            if promotion.stage_id == "render" and promotion.item == "scene-002":
                raise KeyboardInterrupt
            install(promotion, candidate)

        with monkeypatch.context() as patch:
            patch.setattr(Promotion, "install", interrupt)
            assert "Aborted!" in invoke("tick", video.name, success=False)
        assert "Interrupted" in invoke("status", video.name)
        retry = []
    first = clip(video, 1).read_bytes()
    assert not clip(video, 2).exists()
    assert not clip(video, 3).exists()
    invoke("tick", video.name, *retry)
    assert clip(video, 1).read_bytes() == first
    assert clip(video, 2).is_file()
    assert clip(video, 3).is_file()
    assert attempts.read_text().splitlines() == ["#ff0000", "#00ff00", "#00ff00", "#0000ff"]
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]


@pytest.mark.parametrize(
    ("count", "first_cue", "message"),
    [
        (3, "00:00:00,001 --> 00:00:00,002", "no visible frame"),
        (3, "00:00:00,001 --> 00:00:01,001", "inconsistent scene"),
        (256, "00:00:00,000 --> 00:00:00,100", "exceeds 1 MiB"),
    ],
)
def test_preflight_blocks_invalid_timing_and_uncollectable_plans(scenes, count, first_cue, message):
    video, adapter, pack = scenes
    # Replace only the test channel's plan output, before style binds it to the new revision.
    items = []
    cues = []
    for index in range(count):
        start = index * 100
        data = {"start_ms": start, "end_ms": start + 100, "caption": "Nước"}
        items.append({"id": f"scene-{index + 1:03}", "data": data})
        stamps = [f"00:00:{ms // 1000:02},{ms % 1000:03}" for ms in (start, start + 100)]
        interval = " --> ".join(stamps) if index else first_cue
        cues.append(f"{index + 1}\n{interval}\nNước\n")
    srt = "\n".join(cues)
    with (pack / "plan.py").open("a") as script:
        script.write(
            "\nstage = Path(os.environ['REEL_STAGING'])\n"
            f"(stage / 'scenes.json').write_text({json.dumps(items)!r})\n"
            f"(stage / 'captions.srt').write_text({srt!r})\n"
        )
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    approve_style(video)
    assert message in invoke("tick", video.name, success=False)
    assert not adapter.drawn
