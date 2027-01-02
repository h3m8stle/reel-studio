import base64
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import venv
from collections import Counter
from hashlib import sha256
from html import unescape
from pathlib import Path
from unicodedata import normalize

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import set_max_retries
from test_final_speech import ffmpeg
from test_science_shorts import (
    NARRATION,
    ShortAdapter,
    add_take,
    make_short,
    seed_recording,
    stub_word_times,
    video_snapshot,
)
from test_video_review import defect

from reel import captions
from reel.agents import AGENT_ADAPTERS
from reel.artifacts import Promotion
from reel.cli import main
from reel.video import show_gate


class SceneAdapter(ShortAdapter):
    bad_drawing = None

    def __init__(self):
        super().__init__()
        self.drawn = []
        self.draw_items = {}
        self.directions = []

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        if context["stage"] == "judge":
            assert model == "gpt-6.2-astra"
        if context["stage"] != "draw":
            return super().run(model, prompt, work, log, lock_fd, images=images)
        assert json.loads(Path(context["inputs"]["samples"]).read_bytes()) == self.art
        assert Path(context["inputs"]["scene-script"]).read_text() == self.script
        item = json.loads(Path(context["item"]).read_bytes())
        assert model == "gpt-6.2-sol"
        self.drawn.append(item["id"])
        self.draw_items[item["id"]] = item["data"]
        if direction := context["inputs"].get("scene-direction"):
            self.directions.append(Path(direction).read_text())
        color = {"Vì": "#ff0000", "Hơi": "#00ff00", "Nước": "#0000ff"}[item["data"]["caption"].split()[0]]
        if "Use a yellow image." in prompt:
            assert item["id"] == "scene-001"
            color = "#ffff00"
        if "Use a blue image." in prompt:
            assert item["id"] == "scene-002"
            color = "#0088ff"
        layers = [[color, "M 100 100 Q 500 0 900 100 L 900 900 C 700 950 300 950 100 900 Z"]]
        if item["id"] == "scene-002" and self.bad_drawing:
            layers = self.bad_drawing
        (work / "drawing.json").write_text(json.dumps(layers))
        return 0


def invoke(*args, success=True):
    result = CliRunner().invoke(main, args)
    assert (result.exit_code == 0) == success, (result.output, result.exception)
    return result.output


def voiced_take(video, tmp_path, monkeypatch, *, pipeline="short", narration=NARRATION):
    ffmpeg(tmp_path, "-f", "lavfi", "-i", "sine=f=440:d=6:r=48000", "take.wav")
    wav = tmp_path / "take.wav"
    digest = sha256(wav.read_bytes()).hexdigest()
    wav.rename(tmp_path / f"{digest}.wav")
    (video / "video.yaml").write_text(
        f'pipeline: science-shorts.{pipeline}\nparams:\n  recording_sha256: "{digest}"\n  art_direction: ""\n'
    )
    words = [[word, 105 + i * 301, 300 + i * 301] for i, word in enumerate(narration.split())]
    runtime = tmp_path / "runtime/bin/python"
    runtime.parent.mkdir(parents=True)
    runtime.write_text(
        f"""#!{sys.executable}
import array, json, os, subprocess, sys, wave
from pathlib import Path
work = Path(__file__).parent
recognizing = sys.argv[-1] == "--recognize"
short_runner = sys.argv[-2] if recognizing else sys.argv[-1]
def short_identity():
    site = work / "fixture-site"
    native_file = work / "native-identity"
    native = json.loads(native_file.read_text()) if native_file.exists() else "fixture dyld images"
    if site.exists():
        # The shebang wrapper receives -I as an argument; start an isolated
        # interpreter for the actual probe, as the production runtime does.
        code = (
            "import json, runpy, sys\\n"
            "sys.path[:0] = sys.argv[3:]\\n"
            "runtime = runpy.run_path(sys.argv[1])['runtime_digest']()\\n"
            "if sys.argv[2] == 'inference':\\n"
            "    import av.stream, av.subtitles.stream, numpy.fft\\n"
            "lazy = ('av.stream', 'av.subtitles.stream', 'numpy.fft')\\n"
            "images = [name for name in lazy if name in sys.modules]\\n"
            "print(json.dumps([runtime, images]))\\n"
        )
        result = subprocess.run([
            sys.executable, "-I", "-B", "-c", code, short_runner,
            "inference" if recognizing else "probe", str(work / "alternate-site"), str(site)
        ], stdout=subprocess.PIPE)
        if result.returncode:
            sys.exit(result.returncode)
        runtime, images = json.loads(result.stdout)
        return [runtime, json.dumps([native, images])]
    contract = work / "contract"
    return [contract.read_text() if contract.exists() else "Fixture recognizer contract", native]
if short_runner == "short_recognizer_identity.py":
    # A benign arbitrary setting inherited by the stage must not be inherited
    # by either Python subprocess executing the Short recognition contract.
    assert "FIXTURE_STAGE_SETTING" not in os.environ
    identity = short_identity()
    if not recognizing:
        print(json.dumps(identity))
        sys.exit(0)
    if (work / "extra-native-image").exists():
        identity[1] = "an image loaded only during inference"
    Path("recognition-identity.json").write_text(json.dumps(identity))
if (work / "plan-complete").exists() and not recognizing and sys.argv[-1] != 'recognize.py':
    sys.exit("Unexpected repeat transcription")
words = {words!r}
if recognizing or sys.argv[-1] == 'recognize.py':
    with (work / "recognitions").open("a") as calls:
        calls.write("recognize\\n")
    with wave.open(sys.stdin.buffer, 'rb') as stream:
        pcm = array.array('i', stream.readframes(stream.getframerate()))
    hz = sum(a < 0 <= b for a, b in zip(pcm, pcm[1:]))
    assert 420 < hz < 460 or 860 < hz < 900, hz
    if hz > 600:
        words[0][0] = 'Không'
    words = [[*row, 0.95] for row in words]
print(json.dumps(words))
"""
    )
    runtime.chmod(0o755)
    monkeypatch.setenv("REEL_WHISPER_HOME", str(tmp_path))


def test_upgrade_g2_only_short_rollback_then_add_recording_without_reopening_g2(
    channel, tmp_path, monkeypatch
):
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=True)
    pack = channel / "packs/science-shorts"
    original = tmp_path / "g2-only"
    original.mkdir()
    # Frozen G2 pack from the #26 rehearsal (71764a0), including the exact prompts and check.
    names = (
        "check_citations.py",
        "pack.yaml",
        "research.md",
        "review.md",
        "rubric.md",
        "script-format.md",
        "script.md",
        "severities.yaml",
    )
    frozen_pack = Path(__file__).parent / "fixtures/science-shorts-g2"
    for name in names:
        frozen = frozen_pack / name
        if frozen.is_file():
            # An append-only upgrade must retain the original G2 inputs.
            shutil.copyfile(frozen, pack / name)
        shutil.copyfile(pack / name, original / name)
    digest = sha256(b"".join((original / name).read_bytes() for name in names))
    assert digest.hexdigest() == "f561025c1408014ed40af420fe83d594541ee62927cbb79c3427300bff696e5c"
    extended = tmp_path / "extended"
    pack.rename(extended)
    current_manifest = Path(__file__).parents[1] / "src/reel/packs/science-shorts/pack.yaml"
    extended_manifest = yaml.safe_load(current_manifest.read_bytes())
    original_manifest = yaml.safe_load((original / "pack.yaml").read_bytes())
    extended_manifest["checks"]["script-citations"] = original_manifest["checks"]["script-citations"]
    (extended / "pack.yaml").write_text(yaml.safe_dump(extended_manifest))
    original.rename(pack)
    video = channel / "videos/cold-glass"
    (video / "video.yaml").write_text("pipeline: science-shorts.short\n")
    _, _, _, before = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{NARRATION} [C1]")
    assert before["schema_version"] == 1
    baseline = video_snapshot(video)
    (channel / "g1/active").unlink()
    pack.rename(original)
    extended.rename(pack)
    invoke("upgrade", video.name)
    pack.rename(extended)
    original.rename(pack)
    invoke("upgrade", video.name, "--rollback")
    assert video_snapshot(video) == baseline
    assert "g2 (script): approved" in invoke("status", video.name)
    pack.rename(original)
    extended.rename(pack)
    invoke("check")
    invoke("upgrade", video.name)
    voiced_take(video, tmp_path, monkeypatch)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    after = json.loads((video / "state.json").read_bytes())
    assert after["schema_version"] == 2
    assert after["g1_revision"] == before["g1_revision"]
    assert after["gates"]["g2"] == before["gates"]["g2"]
    assert {name: after["stages"][name] for name in before["stages"]} == before["stages"]
    assert [stage for stage, _ in adapter.calls] == ["sources", "script", "review-script", "illustrate"]
    assert "g2 (script): approved" in invoke("status", video.name)
    assert not (video / "artifacts/draw").exists()


@pytest.fixture
def scenes(channel, tmp_path, monkeypatch, request):
    adapter = SceneAdapter()
    if getattr(request, "param", None) == "storyboard":
        adapter.draft_depictions["scene-001"] = "Show liquid drops already on the outside of the glass."
        adapter.draft_depictions["scene-002"] = "Show water leaking from inside the glass."
        adapter.draft_depictions["scene-003"] = "Show drops forming on the outside wall."
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    invoke("pack", "add", "science-shorts")
    pack = channel / "packs/science-shorts"
    if getattr(request, "param", None) == "concat-only":
        # Exercise rendering and concat independently of the presentation checks and G3.
        manifest = pack / "pack.yaml"
        config = yaml.safe_load(manifest.read_text())
        stages = config["pipelines"]["short"]["stages"]
        final_index = next(i for i, stage in enumerate(stages) if stage["id"] == "final")
        del stages[final_index + 1 :]
        stages[final_index] = stages[final_index].copy()
        del stages[final_index]["review"], stages[final_index]["gate"], config["checks"]["final-quality"]
        manifest.write_text(yaml.safe_dump(config))
    mock_short_raster(tmp_path, monkeypatch)
    brief = tmp_path / "brief.md"
    brief.write_text("Why is the glass wet?")
    invoke("check")
    invoke("new", "cold-glass", "--pipeline", "science-shorts.short", "--brief", str(brief))
    _, _, video, _ = seed_recording(channel, CliRunner(), adapter, tmp_path, monkeypatch, f"{NARRATION} [C1]")
    voiced_take(video, tmp_path, monkeypatch)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert not adapter.drawn
    assert not (video / "artifacts/prepare-scenes").exists()
    return video, adapter, pack


def mock_short_raster(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        # Replace only the AppKit process; encode and verify real H.264 on Linux too.
        raster = tmp_path / "osascript"
        raster.write_text(
            "#!/bin/sh\nset -e\n"
            "color=$(grep -o '#[[:xdigit:]]\\{6\\}' scene.json | head -1)\n"
            'ffmpeg -v error -f lavfi -i "color=$color:s=1080x1920" -frames:v 1 -threads 1 off.png\n'
            "cp off.png on.png\n"
        )
        raster.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")


def select_captions(video, style):
    settings = video / "video.yaml"
    config = yaml.safe_load(settings.read_text())
    config["params"]["caption_style"] = style
    settings.write_text(yaml.safe_dump(config))


@pytest.mark.parametrize("style", ["unknown", "kinetic"])
def test_caption_style_failure_preserves_preview_and_plan(scenes, style):
    video, _, _ = scenes
    artifacts = video / "artifacts"
    hook = artifacts / "style/hook.svg"
    before = hook.read_bytes()
    if style == "kinetic":
        # A replacement has a speech interval but no exact match for the accent.
        path = artifacts / "plan/alignment.json"
        evidence = json.loads(path.read_bytes())
        evidence["heard_ms"][6][0] = "khác"
        evidence["estimated_words"] = [7]
        path.write_text(json.dumps(evidence))
    select_captions(video, style)
    error = invoke("tick", video.name, success=False)
    assert ("Unknown caption style" if style == "unknown" else "kinetic requires verified timing") in error
    assert hook.read_bytes() == before
    assert not clip(video, 1).exists()


@pytest.mark.parametrize("missing", ["Chúng", "nước"])
def test_kinetic_needs_only_the_selected_phrase(channel, tmp_path, monkeypatch, missing):
    if missing == "Chúng" and sys.platform != "darwin":
        pytest.skip("Requires AppKit to draw the successful preview")
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False)
    narration = "Vì sao ướt? Chúng đến từ hơi nước trong không khí. Nước đọng lại."
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path)
    rows = [[w, i * 300, i * 300 + 200] for i, w in enumerate(narration.split()) if w != missing]
    # Overlapping recognized words need not end in start order.
    next(row for row in rows if row[0] == "hơi")[2] = 2370
    stub_word_times(tmp_path, monkeypatch, rows)
    select_captions(video, "kinetic")
    style = video / "artifacts/style"
    if missing == "nước":
        error = invoke("tick", video.name, success=False)
        assert "kinetic requires verified timing" in error
        assert "hơi nước" in error
        assert not style.exists()
    else:
        assert "Waiting for gate 'style'" in invoke("tick", video.name)
        text = " ".join((style / "storyboard.md").read_text().split())
        assert "Chúng đến từ hơi nước trong không khí." in text
        board = (style / "mechanism.svg").read_text()
        assert 'data-first="54" data-stop="56" data-emphasis="hơi nước"' in board
        assert 'data-stop="72" data-emphasis="hơi nước"' in board
        assert 'data-emphasis="không khí"' not in board


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS AppKit rasterizer")
@pytest.mark.parametrize(
    ("tail", "heard_tail"),
    [
        ("nguội đi.", "gội đi."),
        ("lắng xuống.", "lắng xuống."),
        ("Nhìn phía bên ngoài,", "Nhìn phía bên ngoài,"),
        ("Hạt nước tạo thành.", "Hạt nước tạo thành."),
    ],
)
def test_kinetic_leaves_cues_without_meaning_units_quiet(channel, tmp_path, monkeypatch, tail, heard_tail):
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False)
    narration = f"Mặt ngoài. Chúng đến từ hơi nước trong không khí. {tail}"
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path)
    heard = narration.removesuffix(tail) + heard_tail
    rows = [[word, i * 300, i * 300 + 200] for i, word in enumerate(heard.split())]
    stub_word_times(tmp_path, monkeypatch, rows)
    select_captions(video, "kinetic")

    result = runner.invoke(main, ["tick", video.name])
    assert result.exit_code == 0, result.output
    assert "Waiting for gate 'style'" in result.output
    artifacts = video / "artifacts"
    alignment = json.loads((artifacts / "plan/alignment.json").read_bytes())
    assert alignment["estimated_words"] == ([11] if tail != heard_tail else [])
    style = artifacts / "style"
    assert 'data-emphasis="Mặt ngoài"' in (style / "hook.svg").read_text()
    assert 'data-emphasis="hơi nước"' in (style / "mechanism.svg").read_text()
    assert f"Caption: {tail}" in (style / "storyboard.md").read_text()
    assert re.findall(r'data-emphasis="([^"]*)"', (style / "payoff.svg").read_text()) == [""]


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS AppKit rasterizer")
def test_short_storyboard_loops_approved_kinetic_plates(channel, tmp_path, monkeypatch):
    runner, _ = make_short(channel, tmp_path, monkeypatch, legacy=False, video_format="short-storyboard")
    adapter = SceneAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{NARRATION} [C1]")
    voiced_take(video, tmp_path, monkeypatch, pipeline="short-storyboard")
    select_captions(video, "kinetic")
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    approve_style(video)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    artifacts = video / "artifacts"
    page = (artifacts / "collect-scenes/storyboard.html").read_text()
    for role in ("hook", "mechanism", "payoff"):
        sample = (artifacts / f"style/{role}.svg").read_text()
        images = re.findall(r"<image .*?</image>", sample)
        assert images
        assert all(image in page for image in images)
    for scene in json.loads((artifacts / "plan/scenes.json").read_bytes()):
        assert adapter.draw_items[scene["id"]]["caption"] == scene["data"]["caption"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS AppKit rasterizer")
@pytest.mark.parametrize(
    ("payoff", "accent", "accent_frames"),
    [
        ("Nước tạo ra những giọt nhỏ xíu.", "giọt nhỏ", (139, 154)),
        ("Nước ngưng tụ (condensation).", "ngưng tụ", (112, 127)),
    ],
)
def test_kinetic_style_matches_encoded_final(channel, tmp_path, monkeypatch, payoff, accent, accent_frames):
    invoke("pack", "add", "science-shorts")
    brief = tmp_path / "brief.md"
    brief.write_text("Why is the glass wet?")
    invoke("new", "cold-glass", "--pipeline", "science-shorts.short", "--brief", str(brief))
    adapter = SceneAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    narration = f"Vì sao mặt ngoài ướt? Hơi lạnh trong không khí kia. {payoff}"
    _, _, video, _ = seed_recording(channel, CliRunner(), adapter, tmp_path, monkeypatch, f"{narration} [C1]")
    voiced_take(video, tmp_path, monkeypatch, narration=narration)
    if accent == "ngưng tụ":
        install_recognition_fixture(tmp_path / "runtime/bin/fixture-site")
    artifacts = video / "artifacts"
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    approve_style(video)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    final = artifacts / "final/final.mp4"
    assert json.loads((artifacts / "extract/speech.json").read_bytes())["key"] is not None

    def sources():
        return [
            sha256((artifacts / path).read_bytes()).hexdigest()
            for path in ("voice/voice.wav", "plan/captions.srt", "plan/alignment.json")
        ] + [show_gate(channel, video.name, "g2").revision]

    def audio():
        return subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(final), "-map", "0:a", "-c", "copy", "-f", "adts", "-"],
            cwd=tmp_path,
            shell=False,
        )

    original, sound = sources(), audio()
    state = json.loads((video / "state.json").read_bytes())
    # Both final stages still validate the current movie. No stage needs another ASR call.
    runtime = tmp_path / "runtime/bin"
    (runtime / "plan-complete").touch()
    prior_recognitions = (runtime / "recognitions").read_bytes()
    select_captions(video, "kinetic")
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    approve_style(video)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert sources() == original
    assert audio() == sound
    assert (runtime / "recognitions").read_bytes() == prior_recognitions
    assert payoff in " ".join((artifacts / "style/storyboard.md").read_text().split())
    updated = json.loads((video / "state.json").read_bytes())
    assert updated["gates"]["g2"] == state["gates"]["g2"]
    for stage in ("voice", "plan", "illustrate"):
        assert updated["stages"][stage] == state["stages"][stage]
    # Sample the actual SVG image states and compare them to decoded final caption pixels.
    for role, phrase, onset, offset in (
        ("hook", "mặt ngoài", 22, 37),
        ("mechanism", "không khí", 76, 91),
        ("payoff", accent, *accent_frames),
    ):
        board = (artifacts / f"style/{role}.svg").read_text()
        images = [dict(re.findall(r'([\w-]+)="([^"]*)"', tag)) for tag in re.findall(r"<image [^>]+>", board)]
        for n in (onset - 1, onset, onset + 7, offset):
            (image,) = [i for i in images if int(i["data-first"]) <= n < int(i["data-stop"])]
            assert image["data-emphasis"] == (phrase if onset <= n < offset else "")
            png = tmp_path / f"{role}-{n}.png"
            png.write_bytes(base64.b64decode(image["href"].split(",")[1]))
            reference = decode(png, "-vf", "crop=880:180:40:28,scale=440:90")
            actual = decode(
                final, "-vf", f"select=eq(n\\,{n}),crop=880:180:100:1408,scale=440:90", "-frames:v", "1"
            )
            assert sum(abs(a - b) for a, b in zip(reference, actual, strict=True)) / len(reference) < 6
            gold = sum(
                r > 195 and g > 140 and b < 135
                for r, g, b in zip(actual[::3], actual[1::3], actual[2::3], strict=True)
            )
            assert (gold > 80) == (onset <= n < offset)


def assert_invalid_plan_blocks_style(video):
    plan = video / "artifacts/plan"
    original = {name: (plan / name).read_bytes() for name in ("beats.json", "scenes.json", "captions.srt")}

    def change_hook(caption):
        beats = json.loads(original["beats.json"])
        scenes = json.loads(original["scenes.json"])
        subtitles = original["captions.srt"].decode().replace(beats["hook"], caption, 1)
        beats["hook"] = caption
        scenes[0]["data"]["caption"] = caption
        return {"beats.json": json.dumps(beats), "scenes.json": json.dumps(scenes), "captions.srt": subtitles}

    changed = change_hook("A different hook")
    for updates, message in (
        ({"beats.json": changed["beats.json"]}, "beats.json: hook does not match scene-001"),
        ({"scenes.json": changed["scenes.json"]}, "scene-001: inconsistent scene or SRT cue"),
        ({"captions.srt": changed["captions.srt"]}, "scene-001: inconsistent scene or SRT cue"),
        (
            change_hook("Nước\u0085đá"),
            "Expected one or two nonempty caption lines without control characters.",
        ),
        (change_hook("Nước\ufffeđá"), "Caption contains a character not allowed in SVG."),
        (change_hook("Nước\uffffđá"), "Caption contains a character not allowed in SVG."),
    ):
        for filename, contents in updates.items():
            (plan / filename).write_text(contents, encoding="utf-8")
        failed = invoke("tick", video.name, success=False)
        assert "Stage 'style' failed" in failed
        assert message in failed
        assert "style (style): waiting" not in invoke("status", video.name)

        for filename in updates:
            (plan / filename).write_bytes(original[filename])
        assert "Waiting for gate 'style'" in invoke("tick", video.name)


def assert_rendered_style_captions(artifacts):
    expected = ("Vì sao ly lạnh bị ướt?", "Hơi nước trong\nkhông khí gặp lạnh.", "Nước ngưng tụ\nthành giọt.")
    subtitles = (artifacts / "plan/captions.srt").read_text().strip().split("\n\n")
    items = json.loads((artifacts / "collect-scenes/render.json").read_bytes())
    for i, (role, caption) in enumerate(zip(("hook", "mechanism", "payoff"), expected, strict=True)):
        svg = (artifacts / f"style/{role}.svg").read_text(encoding="utf-8")
        preview = "\n".join(map(unescape, re.findall(r"<text\b[^>]*>([^<]*)</text>", svg)))
        assert preview == subtitles[i].split("\n", 2)[2] == items[i]["data"]["caption"] == caption


def test_short_invalid_plan_blocks_style(scenes):
    video, adapter, _ = scenes
    assert_invalid_plan_blocks_style(video)
    assert not adapter.drawn


def approve_style(video):
    revision = show_gate(video.parents[1], video.name, "style").revision
    invoke("approve", video.name, "style", revision)


def install_changed_captions(tmp_path, monkeypatch):
    # Give python3 (including -I probes) its own installed contract without editing the checkout.
    runtime = tmp_path / "updated"
    venv.EnvBuilder(symlinks=True).create(runtime)
    site = next(runtime.glob("lib/python*/site-packages"))
    (site / "dependencies.pth").write_text(
        "".join(f"{path}\n" for path in sys.path if path and Path(path).is_dir())
    )
    package = site / "reel"
    package.mkdir()
    (package / "__init__.py").write_text(
        "from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n"
    )
    (package / "captions.py").write_bytes(Path(captions.__file__).read_bytes() + b"\n# New implementation\n")
    monkeypatch.setenv("PATH", f"{runtime / 'bin'}:{os.environ['PATH']}")


def test_installed_captions_revalidate_cached_short(scenes, tmp_path, monkeypatch):
    video, _, _ = scenes
    approve_style(video)
    invoke("tick", video.name)
    state = video / "state.json"
    before = json.loads(state.read_bytes())["stages"]
    install_changed_captions(tmp_path, monkeypatch)
    assert "plan: stale" in invoke("status", video.name)
    invoke("tick", video.name)
    after = json.loads(state.read_bytes())["stages"]
    for stage in ("plan", "style", "prepare-scenes"):
        assert before[stage]["fingerprint"] != after[stage]["fingerprint"]
    assert before["voice"] == after["voice"]


def test_frame_rounding_changes_style_approval(scenes):
    video, _, pack = scenes
    board = video / "artifacts/style/storyboard.md"
    hook = video / "artifacts/style/hook.svg"
    before = hook.read_bytes()
    approve_style(video)
    clock = pack / "scene_plan.py"
    clock.write_text(clock.read_text().replace("(ms * 30 + 999) // 1000", "ms * 30 // 1000"))
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert hook.read_bytes() != before
    assert "Caption frames: 3–54" in board.read_text()
    assert not clip(video, 1).exists()


@pytest.mark.parametrize(
    ("artifact", "field", "value"),
    [
        ("collect-scenes/render.json", "caption", "Một câu khác."),
        ("collect-scenes/render.json", "on", 5),
        ("collect-scenes/render.json", "off", 54),
        ("prepare-scenes/timing.json", "on", 5),
    ],
)
def test_short_rejects_changed_render_item_before_raster(
    scenes, tmp_path, monkeypatch, artifact, field, value
):
    video, _, _ = scenes
    approve_style(video)
    invoke("tick", video.name)
    path = video / "artifacts" / artifact
    items = json.loads(path.read_bytes())
    items[0]["data"][field] = value
    path.write_text(json.dumps(items))
    marker = tmp_path / "raster-called"
    raster = tmp_path / "osascript"
    raster.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    raster.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert "differs from the approved caption plan" in invoke("tick", video.name, success=False)
    assert not marker.exists()


@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_short_keeps_original_unicode_in_protected_units(channel, tmp_path, monkeypatch, form):
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False)
    unit = normalize(form, "mặt ngoài")
    air = normalize(form, "không khí")
    narration = f"Ta nhìn {unit} cái hộp. Đo nhiệt độ {air} quanh hộp nhé. Xong rồi."
    _, _, video, _ = seed_recording(channel, runner, adapter, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path)
    words = [[w, i * 300, i * 300 + 200] for i, w in enumerate(narration.split())]
    stub_word_times(tmp_path, monkeypatch, words)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    plan = video / "artifacts/plan"
    cards = json.loads((plan / "scenes.json").read_bytes())
    assert unit in cards[0]["data"]["caption"]
    assert air in cards[1]["data"]["caption"]
    assert (plan / "captions.srt").read_text() == (
        f"1\n00:00:00,000 --> 00:00:01,700\nTa nhìn {unit.split()[0]}\n{unit.split()[1]} cái hộp.\n\n"
        f"2\n00:00:01,800 --> 00:00:04,100\nĐo nhiệt độ {air.split()[0]}\n{air.split()[1]} quanh hộp nhé.\n\n"
        "3\n00:00:04,200 --> 00:00:04,700\nXong rồi.\n"
    )


@pytest.mark.parametrize(
    ("pipeline", "see"),
    [("short", "thấy"), ("short-storyboard", "thấy"), ("short-storyboard", normalize("NFD", "thấy"))],
)
def test_short_render_holds_preview_across_clause_tail(channel, tmp_path, monkeypatch, pipeline, see):
    invoke("pack", "add", "science-shorts")
    if pipeline == "short":
        # Stop after the real clips. The synthetic take is not a final speech fixture.
        manifest = channel / "packs/science-shorts/pack.yaml"
        config = yaml.safe_load(manifest.read_text())
        stages = config["pipelines"]["short"]["stages"]
        del stages[next(i for i, stage in enumerate(stages) if stage["id"] == "final") :]
        manifest.write_text(yaml.safe_dump(config))
        mock_short_raster(tmp_path, monkeypatch)
    brief = tmp_path / "brief.md"
    brief.write_text("Explain a color change.")
    invoke("new", "cold-glass", "--pipeline", f"science-shorts.{pipeline}", "--brief", str(brief))
    adapter = SceneAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    narration = (
        f"Vì sao có màu? Hơi ấm làm cho ta {see} rõ hơn cả một dải màu đỏ, "
        "Nước ở đây có thể làm ta thấy màu xanh rất rõ."
    )
    _, _, video, _ = seed_recording(channel, CliRunner(), adapter, tmp_path, monkeypatch, f"{narration} [C1]")
    add_take(video, tmp_path, seconds=10, video_format=pipeline)
    # Leave a visible three-frame gap between source cues; the card spans the cut.
    words = [[word, i * 300, i * 300 + 200] for i, word in enumerate(narration.split())]
    stub_word_times(tmp_path, monkeypatch, words)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    artifacts = video / "artifacts"
    board = (artifacts / "style/mechanism.svg").read_text()
    preview = "\n".join(re.findall(r"<text\b[^>]*>([^<]*)</text>", board))
    assert preview == f"Hơi ấm làm cho ta {see} rõ\nhơn cả một dải màu đỏ,"
    if sys.platform != "darwin":
        assert 'font-size="51"' in board
    review = (artifacts / "style/storyboard.md").read_text()
    assert f"Caption: {preview}" in review
    assert "Caption frames: 36–144" in review
    assert "Caption frames: 144–150" in review
    approve_style(video)
    result = invoke("tick", video.name)
    if pipeline == "short-storyboard":
        assert "Waiting for gate 'storyboard'" in result
        html = (artifacts / "collect-scenes/storyboard.html").read_text()
        assert "Caption: 1.200–4.800 s (frames 36–144)" in html
        assert "Caption: 4.800–5.000 s (frames 144–150)" in html
        assert html.count(f'lang="vi">{preview}</p>') == 2
    elif sys.platform == "darwin":
        for number, visible in ((2, [True] * 108), (3, [True] * 6 + [False] * 3)):
            crop = decode(clip(video, number), "-vf", "crop=960:236:60:1380,scale=480:118,format=gray")
            size = 480 * 118 * 3
            assert [max(crop[i : i + size]) > 220 for i in range(0, len(crop), size)] == visible
    items = json.loads((artifacts / "collect-scenes/render.json").read_bytes())
    lead, tail = (item["data"] for item in items[1:3])
    assert lead["caption"] == tail["caption"] == preview
    assert (lead["on"], lead["off"], tail["on"], tail["off"]) == (0, 108, 0, 6)
    assert (artifacts / "plan/captions.srt").read_text() == (
        "1\n00:00:00,000 --> 00:00:01,100\nVì sao có màu?\n\n"
        f"2\n00:00:01,200 --> 00:00:04,700\nHơi ấm làm cho ta {see}\nrõ hơn cả một dải màu\n\n"
        "3\n00:00:04,800 --> 00:00:05,000\nđỏ,\n\n"
        "4\n00:00:05,100 --> 00:00:08,600\nNước ở đây có thể làm ta\nthấy màu xanh rất rõ.\n"
    )


@pytest.mark.parametrize(
    ("name", "original", "replacement"),
    [
        ("raster.js", "layout.card_y", "(layout.card_y + 10)"),
        ("video_format.py", "60, 1380, 960", "60, 1390, 960"),
        ("render.py", "between(n,", "between(n+1,"),
    ],
)
def test_short_rejects_recipe_changed_during_draw(scenes, tmp_path, monkeypatch, name, original, replacement):
    video, adapter, pack = scenes
    approve_style(video)
    draw = adapter.run
    marker = tmp_path / "raster-called"

    def change_recipe(*args, **kwargs):
        result = draw(*args, **kwargs)
        if len(adapter.drawn) == 1:
            path = pack / name
            source = path.read_text()
            assert original in source
            path.write_text(source.replace(original, replacement))
            # Style measurement already ran. Any subsequent raster call is a failure.
            raster = tmp_path / "osascript"
            raster.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
            raster.chmod(0o755)
            monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        return result

    monkeypatch.setattr(adapter, "run", change_recipe)
    error = invoke("tick", video.name, success=False)
    assert "render[scene-001]" in error
    assert "differs from the approved renderer recipe" in error
    assert not marker.exists()
    assert not clip(video, 1).exists()


@pytest.mark.parametrize("swap", ["restore-on-import", "stale-cache"])
def test_short_executes_only_approved_overlay(scenes, tmp_path, monkeypatch, swap):
    video, adapter, pack = scenes
    approve_style(video)
    draw = adapter.run
    marker = tmp_path / "wrong-overlay"
    renderer = pack / "render.py"
    original = renderer.read_bytes()
    saved = tmp_path / "approved.py"
    saved.write_bytes(original)

    def replace_at_draw(*args, **kwargs):
        result = draw(*args, **kwargs)
        if len(adapter.drawn) == 1:
            # The changed module restores the approved path while loading. A second
            # read for the digest would bless a different overlay than the one loaded.
            changed = (
                "from pathlib import Path\n"
                f"Path(__file__).write_bytes(Path({str(saved)!r}).read_bytes())\n"
                "def render(canvas):\n"
                f"    Path({str(marker)!r}).touch()\n"
                "    raise ValueError('Unapproved overlay ran')\n"
            ).encode()
            stamp = renderer.stat().st_mtime_ns
            renderer.write_bytes(changed.ljust(len(original)))
            if swap == "stale-cache":
                os.utime(renderer, ns=(stamp, stamp))
                py_compile.compile(
                    str(renderer), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP
                )
                renderer.write_bytes(original)
                os.utime(renderer, ns=(stamp, stamp))
        return result

    monkeypatch.setattr(adapter, "run", replace_at_draw)
    if swap == "restore-on-import":
        error = invoke("tick", video.name, success=False)
        assert "differs from the approved renderer recipe" in error
        assert not clip(video, 1).exists()
    else:
        assert "Waiting for gate 'g3'" in invoke("tick", video.name)
        assert clip(video, 1).is_file()
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires AppKit text measurements")
def test_short_measures_stamped_raster_on_both_style_passes(scenes, tmp_path, monkeypatch):
    video, _, pack = scenes
    raster = pack / "raster.js"
    measurements = tmp_path / "measurements"
    wrapper = tmp_path / "osascript"
    wrapper.write_text(
        f"""#!{sys.executable}
import subprocess, sys
from pathlib import Path

command = [{shutil.which("osascript")!r}, *sys.argv[1:]]
if sys.argv[4:] and sys.argv[4] == 'measure':
    live = Path({str(raster)!r})
    original = live.read_bytes()
    try:
        live.write_text("throw Error('measured unapproved raster')")
        subprocess.run(command, check=True)
    finally:
        live.write_bytes(original)
    with Path({str(measurements)!r}).open('a') as log:
        print('measured', file=log)
else:
    subprocess.run(command, check=True)
"""
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    config = video / "video.yaml"
    config.write_text(config.read_text().replace('art_direction: ""', 'art_direction: "Use a plain sky."'))
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert measurements.read_text().splitlines() == ["measured"]
    approve_style(video)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert measurements.read_text().splitlines() == ["measured", "measured"]


def test_short_rejects_preview_from_another_renderer_recipe(scenes):
    video, adapter, pack = scenes
    hook = video / "artifacts/style/hook.svg"
    previous = hook.read_bytes()
    with (pack / "render.py").open("a") as renderer:
        renderer.write("\n# Revised renderer recipe\n")
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    hook.write_bytes(previous)
    approve_style(video)
    assert "hook.svg differs from the style samples" in invoke("tick", video.name, success=False)
    assert not adapter.drawn


@pytest.mark.parametrize("scenes", ["storyboard"], indirect=True)
def test_style_storyboard_edits_only_the_matching_drawing(scenes):
    video, adapter, _ = scenes
    initial = invoke("gate", "show", video.name, "style")
    assert "Depiction: Show water leaking from inside the glass." in initial
    assert initial.index("## scene-001") < initial.index("## scene-002") < initial.index("## scene-003")
    plan = video / "artifacts/plan"
    before = [(plan / name).read_bytes() for name in ("scenes.json", "captions.srt")]
    previous = show_gate(video.parents[1], video.name, "style").revision
    config = video / "video.yaml"
    config.write_text(
        config.read_text().replace(
            '  art_direction: ""',
            "  art_direction: |\n"
            "    Keep the silhouette plain.\n"
            "      scene-002 depiction: Show vapor from the air meeting the outside of the glass.\n"
            "      scene-002 focus: Highlight the outside wall, not water leaking through it.",
        )
    )
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    assert not adapter.drawn
    revised = invoke("gate", "show", video.name, "style")
    assert "Depiction: Show vapor from the air meeting the outside of the glass." in revised
    assert "Focus: Highlight the outside wall, not water leaking through it." in revised
    invoke("approve", video.name, "style", previous, success=False)
    approve_style(video)
    invoke("tick", video.name)
    assert (
        adapter.draw_items["scene-001"]["depiction"]
        == "Show liquid drops already on the outside of the glass."
    )
    assert adapter.draw_items["scene-002"]["depiction"] == (
        "Show vapor from the air meeting the outside of the glass."
    )
    assert adapter.draw_items["scene-002"]["focus"] == (
        "Highlight the outside wall, not water leaking through it."
    )
    assert adapter.draw_items["scene-003"]["focus"] == ""
    assert adapter.draw_items["scene-003"]["depiction"] == "Show drops forming on the outside wall."
    assert adapter.directions == ["Keep the silhouette plain."] * 3
    assert [(plan / name).read_bytes() for name in ("scenes.json", "captions.srt")] == before


@pytest.mark.parametrize(
    ("edits", "error"),
    [
        ("scene-999 depiction: Unknown", "Unknown scene or duplicate storyboard edit"),
        (
            "scene-002 depiction: First\n  scene-002 depiction: Second",
            "Unknown scene or duplicate storyboard edit",
        ),
        ("Keep the silhouette plain. scene-002 depiction: Folded", "YAML literal block"),
        ("scene-001 depiction: First scene-002 focus: Folded", "YAML literal block"),
    ],
)
def test_style_refuses_invalid_storyboard_edits(scenes, edits, error):
    video, adapter, _ = scenes
    config = video / "video.yaml"
    settings = yaml.safe_load(config.read_bytes())
    settings["params"]["art_direction"] = edits
    config.write_text(yaml.safe_dump(settings))
    assert error in invoke("tick", video.name, success=False)
    assert not adapter.drawn


@pytest.mark.parametrize(
    "shape",
    ["M 0 0" + " L 1 1" * 700 + " Z", "M 0 0 L 1 1 Z; run()", "M 100 100 L 900 900 Z"],
    ids=["oversized", "invalid-syntax", "no-fill"],
)
def test_repair_only_invalid_drawing_before_collecting_in_plan_order(scenes, shape):
    video, adapter, _ = scenes
    approve_style(video)
    adapter.bad_drawing = [["#ff0000", shape]]
    failed = invoke("tick", video.name, success=False)
    assert "draw[scene-002]" in failed
    assert "scene-drawing did not pass" in failed
    assert not (video / "artifacts/draw/items/scene-002/drawing.json").exists()
    adapter.bad_drawing = None
    invoke("tick", video.name, "--retry-item", "draw[scene-002]")
    assert adapter.drawn == ["scene-001", "scene-002", "scene-002", "scene-003"]
    items = json.loads((video / "artifacts/collect-scenes/render.json").read_bytes())
    assert [item["data"]["layers"][0][0] for item in items] == ["#ff0000", "#00ff00", "#0000ff"]
    assert sum(item["data"]["frames"] for item in items) == 180


def install_recognition_fixture(site):
    """Small wheel inventory with the same two lazy imports as the real recipe."""
    dependencies = {
        "faster-whisper": [
            "av",
            "ctranslate2",
            "huggingface-hub",
            "onnxruntime",
            "tokenizers",
            "tqdm; python_version >= '3.12'",
            "unused; extra == 'test'",
        ],
        "ctranslate2": ["numpy"],
        "tqdm": ["fixture-progress-io"],
        "av": [],
        "huggingface-hub": [],
        "numpy": [],
        "onnxruntime": [],
        "tokenizers": [],
        "fixture-progress-io": [],
    }
    for name, requirements in dependencies.items():
        module = name.replace("-", "_")
        entry = f"{module}.py" if name == "fixture-progress-io" else f"{module}/__init__.py"
        sources = {entry: b""}
        if name == "faster-whisper":
            sources[entry] = b"import tqdm\n\nclass WhisperModel: pass\n"
        elif name == "tqdm":
            sources[entry] = b"import fixture_progress_io\n"
        elif name == "ctranslate2":
            sources["ctranslate2/_ext.so"] = b"original native code"
        elif name == "av":
            sources["av/stream.py"] = b"\n"
            sources["av/subtitles/__init__.py"] = b"\n"
            sources["av/subtitles/stream.py"] = b"\n"
        elif name == "numpy":
            sources["numpy/fft.py"] = b"\n"
        for path, content in sources.items():
            file = site / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        info = site / f"{module}-1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Name: {name}\nVersion: 1.0\n" + "".join(f"Requires-Dist: {req}\n" for req in requirements)
        )
        (info / "RECORD").write_text("".join(f"{path},,\n" for path in sources))


@pytest.mark.parametrize(
    "changed",
    [
        "script",
        "recognizer",
        "contract",
        "receipt",
        "native-replaced",
        "native-missing",
        "dependency-replaced",
        "dependency-missing",
        "dependency-other-origin",
        "images-unavailable",
        "images-inference-only",
    ],
)
def test_final_speech_reuse_misses_when_inputs_or_receipt_change(scenes, tmp_path, monkeypatch, changed):
    video, _, pack = scenes
    monkeypatch.setenv("FIXTURE_STAGE_SETTING", "not part of the recognizer contract")
    runtime = tmp_path / "runtime/bin"
    site = runtime / "fixture-site"
    native = site / "ctranslate2/_ext.so"
    if changed.startswith(("native-", "dependency-")):
        install_recognition_fixture(site)
    approve_style(video)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    calls = runtime / "recognitions"
    before = calls.read_bytes()
    if changed == "recognizer":
        with (pack / "recognize.py").open("a") as script:
            script.write("\n# A new recognition recipe.\n")
    elif changed == "contract":
        (runtime / "contract").write_text("changed fixture runtime package version")
    elif changed == "native-replaced":
        native.write_bytes(b"modified native code")
    elif changed == "native-missing":
        native.unlink()
    elif changed == "dependency-replaced":
        (site / "fixture_progress_io.py").write_text("# same version, different code\n")
    elif changed == "dependency-missing":
        (site / "tqdm/__init__.py").unlink()
    elif changed == "dependency-other-origin":
        # Another source location provides the same legitimate module. The
        # installed wheel and its metadata have not changed.
        alternate = runtime / "alternate-site"
        alternate.mkdir()
        shutil.copyfile(site / "fixture_progress_io.py", alternate / "fixture_progress_io.py")
    elif changed.startswith("images-"):
        images = "changed fixture dyld images" if changed == "images-inference-only" else None
        (runtime / "native-identity").write_text(json.dumps(images))
        if images is not None:
            (runtime / "extra-native-image").touch()
    elif changed == "receipt":
        receipt = video / "artifacts/extract/speech.json"
        data = json.loads(receipt.read_bytes())
        data["rows"] = "[]"
        receipt.write_text(json.dumps(data))
    # Force extraction to run again without editing approved G2 or changing the movie.
    # The script case changes only the raw script snapshot at the command boundary.
    extractor = pack / "short_extract.py"
    if changed == "script":
        wrapper = pack / "read_script_variant.py"
        wrapper.write_text(
            "import json, os, runpy\n"
            "from pathlib import Path\n"
            "inputs = json.loads(os.environ['REEL_INPUTS'])\n"
            "original = Path(inputs['script'])\n"
            "variant = Path(os.environ['REEL_STAGING'], 'variant.md')\n"
            "variant.write_bytes(original.read_bytes() + b'\\n')\n"
            "inputs['script'] = str(variant)\n"
            "os.environ['REEL_INPUTS'] = json.dumps(inputs)\n"
            "runpy.run_path('short_extract.py', run_name='__main__')\n"
        )
        manifest = pack / "pack.yaml"
        config = yaml.safe_load(manifest.read_text())
        for stage in config["pipelines"]["short"]["stages"]:
            if stage["id"] == "extract":
                stage["command"][2] = wrapper.name
                stage["uses"].append(wrapper.name)
        manifest.write_text(yaml.safe_dump(config))
    else:
        with extractor.open("a") as script:
            script.write("\n# Re-extract this final through the real speech check.\n")
    if changed.endswith(("-missing", "-other-origin")):
        receipt = video / "artifacts/extract/speech.json"
        approved = receipt.read_bytes()
        failed = invoke("tick", video.name, success=False)
        assert "Cannot verify the local Whisper recognition contract" in failed
        if changed == "dependency-other-origin":
            assert "Unverified recognition module 'fixture_progress_io'" in failed
        assert calls.read_bytes() == before
        assert receipt.read_bytes() == approved
    else:
        assert "Waiting for gate 'g3'" in invoke("tick", video.name)
        assert calls.read_bytes().startswith(before + b"recognize\n")
        if changed.startswith("images-"):
            receipt = video / "artifacts/extract/speech.json"
            assert json.loads(receipt.read_bytes())["key"] is None
            after = calls.read_bytes()
            with extractor.open("a") as script:
                script.write("\n# Confirm another extraction cannot reuse ambiguous evidence.\n")
            assert "Waiting for gate 'g3'" in invoke("tick", video.name)
            # Assembly imports the edited verifier; both it and extraction
            # must recognize again, not reuse the non-reusable receipt.
            assert calls.read_bytes() == after + b"recognize\n" * 2


def test_final_has_ordered_frames_and_rechecks_replaced_speech_with_unchanged_srt(scenes, tmp_path):
    video, adapter, _ = scenes
    approve_style(video)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "Cross-review: clear" in invoke("gate", "show", video.name, "g3")
    artifacts = video / "artifacts"
    assert_rendered_style_captions(artifacts)
    final = artifacts / "final/final.mp4"
    pixels = decode(final, "-vf", "crop=2:2:540:790")
    assert len(pixels) == 180 * 12
    for start, end, channel in [(0, 58, 0), (58, 121, 1), (121, 180, 2)]:
        assert min(pixels[start * 12 + channel : end * 12 : 3]) > 230
        assert max(pixels[start * 12 + (channel + 1) % 3 : end * 12 : 3]) < 25
    evidence = artifacts / "extract/evidence"
    assert json.loads((evidence / "index.json").read_bytes())["scene_spans"] == [
        {"start_ms": 0, "end_ms": 1934, "target": "draw[scene-001]"},
        {"start_ms": 1934, "end_ms": 4034, "target": "draw[scene-002]"},
        {"start_ms": 4034, "end_ms": 6000, "target": "draw[scene-003]"},
    ]
    heard = evidence / "narration.json"
    original = heard.read_bytes()
    assert json.loads(original)[0]["text"] == "Vì"
    subtitles = (evidence / "subtitles.srt").read_bytes()
    assert len(adapter.judge.calls) == 1
    recognition_calls = tmp_path / "runtime/bin/recognitions"
    before = recognition_calls.read_bytes()
    ffmpeg(
        tmp_path,
        "-i",
        str(final),
        "-f",
        "lavfi",
        "-i",
        "sine=f=880:d=6:r=48000",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "copy",
        "-af",
        "loudnorm=I=-12:TP=-2",
        "-ar",
        "48000",
        "-c:a",
        "aac",
        "changed.mp4",
    )
    (tmp_path / "changed.mp4").replace(final)
    failed = invoke("tick", video.name, success=False)
    assert "extract" in failed
    assert "G2 word 1" in failed
    assert (artifacts / "plan/captions.srt").read_bytes() == subtitles
    assert recognition_calls.read_bytes() == before + b"recognize\n"
    assert heard.read_bytes() == original
    assert len(adapter.judge.calls) == 1


def retime_first_cut(final, tmp_path):
    # Hold frame 57 through frame 65 and drop eight frames from scene 2.
    ffmpeg(
        tmp_path,
        "-i",
        str(final),
        "-filter_complex",
        "[0:v]trim=end_frame=58,tpad=stop_mode=clone:stop=8[a];"
        "[0:v]trim=start_frame=66,setpts=PTS-STARTPTS[b];[a][b]concat=n=2:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        "0:a",
        "-c:a",
        "copy",
        "-c:v",
        "libx264",
        "-bf",
        "0",
        "-video_track_timescale",
        "30",
        "retimed.mp4",
    )
    (tmp_path / "retimed.mp4").replace(final)
    pixels = decode(final, "-vf", "crop=2:2:540:790")
    assert len(pixels) == 180 * 12
    assert pixels[60 * 12] > 230
    assert pixels[65 * 12] > 230
    assert pixels[66 * 12 + 1] > 230


def test_retimed_final_has_no_scene_map_for_automatic_repair(scenes, tmp_path):
    video, adapter, _ = scenes
    approve_style(video)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    artifacts = video / "artifacts"
    final = artifacts / "final/final.mp4"
    index = artifacts / "extract/evidence/index.json"
    assert json.loads(index.read_bytes())["scene_spans"][0]["end_ms"] == 1934
    retime_first_cut(final, tmp_path)

    def review(number):
        snapshot = Path(adapter.judge.calls[-1]["inputs"]["evidence"])
        evidence = json.loads((snapshot / "index.json").read_bytes())
        if "scene_spans" in evidence:
            return [defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000")]
        adapter.judge.cannot_judge = [{"item": "visual-review", "reason": "00:02.000 has no verified scene"}]
        return []

    adapter.judge.defects = review
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    refreshed = json.loads(index.read_bytes())
    assert refreshed["final_sha256"] == sha256(final.read_bytes()).hexdigest()
    assert "scene_spans" not in refreshed
    assert "cannot_judge" in invoke("gate", "show", video.name, "g3")
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]


def allow_final_repair(pack):
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_bytes())
    judge = next(stage for stage in config["pipelines"]["short"]["stages"] if stage["id"] == "judge")
    judge["rubric"]["targets"].append("final")
    manifest.write_text(yaml.safe_dump(config))


def first_subtitle_defect(evidence):
    cue = json.loads((evidence / "index.json").read_bytes())["subtitles"][0]
    return defect(target="final", location=f"subtitle:{cue['start_ms']}-{cue['end_ms']}", excerpt=cue["text"])


@pytest.mark.parametrize("response", ["open", "omitted", "resolved"])
@pytest.mark.parametrize("initial_escalation", ["no_progress", "cannot_judge"])
def test_g3_escalates_unmapped_previous_visual_defect(scenes, tmp_path, response, initial_escalation):
    video, adapter, pack = scenes
    approve_style(video)
    problem = defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000")
    problem["suggestion"] = "Keep the water outside the glass."
    if response == "open":
        allow_final_repair(pack)

    def initial_review(_):
        if response != "open":
            return [problem]
        snapshot = Path(adapter.judge.calls[-1]["inputs"]["evidence"])
        return [problem, dict(first_subtitle_defect(snapshot), code="cosmetic")]

    adapter.judge.defects = initial_review
    if initial_escalation == "cannot_judge":
        adapter.judge.cannot_judge = [{"item": "visual-review", "reason": "Other frames need a human."}]
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    shown = invoke("gate", "show", video.name, "g3")
    assert initial_escalation in shown
    previous_revision = show_gate(video.parents[1], video.name, "g3").revision
    previous_review = sha256((video / "artifacts/judge/review.json").read_bytes()).hexdigest()
    previous_media = json.loads((video / "state.json").read_bytes())["gates"]["g3"]["cross_review"][
        "media_revision"
    ]
    artwork = list(adapter.drawn)
    reviewed = len(adapter.judge.calls)
    final = video / "artifacts/final/final.mp4"
    retime_first_cut(final, tmp_path)
    edited = sha256(final.read_bytes()).hexdigest()
    adapter.judge.cannot_judge = [{"item": "visual-review", "reason": "00:02.000 has no verified scene"}]
    if response == "open":
        evidence = video / "artifacts/extract/evidence"
        cosmetic = dict(first_subtitle_defect(evidence), code="cosmetic", status="resolved")
        adapter.judge.defects = lambda _: [problem, cosmetic]
    else:
        adapter.judge.defects = lambda _: [dict(problem, status="resolved")] if response == "resolved" else []

    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    shown = invoke("gate", "show", video.name, "g3")
    assert "cannot_judge" in shown
    assert "Unmapped previous defect" in shown
    assert "bad-frame at tile:1:2: '00:02.000'" in shown
    assert "historical target: draw[scene-002]" in shown
    assert f"Previous review SHA-256: {previous_review}" in shown
    assert f"Previous media revision (final and evidence): {previous_media}" in shown
    assert "Blocking defect:" not in shown
    revision = show_gate(video.parents[1], video.name, "g3").revision
    assert revision != previous_revision
    assert "--accept-defects" in invoke("approve", video.name, "g3", revision, success=False)
    assert "does not match" in invoke(
        "reject", video.name, "g3", previous_revision, "--note", "Wrong revision.", success=False
    )
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert len(adapter.judge.calls) == reviewed + 1
    assert adapter.drawn == artwork
    assert sha256(final.read_bytes()).hexdigest() == edited
    if response == "open":
        report = video / "artifacts/judge/review.json"
        verified = report.read_bytes()
        report.write_text('{"defects": []}')
        assert "Restore the last promoted video review" in invoke("tick", video.name, success=False)
        assert len(adapter.judge.calls) == reviewed + 1
        report.write_bytes(verified)

        # Fail the reviewer on updated media, then allow another run with an updated rubric.
        # The waiver is about this failed attempt, not the last promoted review's history.
        ffmpeg(
            tmp_path, "-i", str(final), "-map", "0", "-c", "copy", "-metadata", "comment=changed", "new.mp4"
        )
        (tmp_path / "new.mp4").replace(final)
        assert sha256(final.read_bytes()).hexdigest() != edited
        set_max_retries(video.parents[1], 0)
        adapter.judge.defects = lambda _: [dict(problem, code="unknown-code")]
        assert "does not define" in invoke("tick", video.name, success=False)
        assert "Waiting for gate 'g3'" in invoke("tick", video.name)
        shown = invoke("gate", "show", video.name, "g3")
        assert "reviewer_failed" in shown
        assert "Unmapped previous defect" in shown
        waived_revision = show_gate(video.parents[1], video.name, "g3").revision
        report.write_text('{"defects": []}')
        assert "Restore the last promoted video review" in invoke(
            "approve",
            video.name,
            "g3",
            waived_revision,
            "--accept-defects",
            "--reason",
            "Manually reviewed.",
            success=False,
        )
        assert show_gate(video.parents[1], video.name, "g3").revision == waived_revision
        report.write_bytes(verified)
        assert "Unmapped previous defect" in invoke("gate", "show", video.name, "g3")
        rubric = pack / "video-severities.yaml"
        rubric.write_text(rubric.read_text().replace("cosmetic: minor", "cosmetic: major"))
        adapter.judge.defects = lambda _: []
        adapter.judge.cannot_judge = []
        tick = invoke("tick", video.name)
        assert "Waiting for gate 'g3'" in tick
        assert "cannot be read with the current rubric" in tick
        shown = invoke("gate", "show", video.name, "g3")
        assert "cannot_judge" in shown
        assert f"Previous review SHA-256: {previous_review}" in shown
        assert adapter.drawn == artwork
        revision = show_gate(video.parents[1], video.name, "g3").revision
        assert "--accept-defects" in invoke("approve", video.name, "g3", revision, success=False)
        invoke("approve", video.name, "g3", revision, "--accept-defects", "--reason", "Manually reviewed.")
        shown = invoke("gate", "show", video.name, "g3")
        assert "Accepted by owner: cannot_judge (" in shown
        assert "Accepted by owner: bad-frame" not in shown
        assert "Unmapped previous defect (still unresolved)" in shown
    else:
        invoke("reject", video.name, "g3", revision, "--note", "Restore the planned cut.")
        adapter.judge.cannot_judge = []
        adapter.judge.defects = lambda _: []
        assert "Waiting for gate 'g3'" in invoke("tick", video.name)
        assert "Cross-review: clear" in invoke("gate", "show", video.name, "g3")
        assert adapter.drawn == artwork


@pytest.mark.parametrize("response", ["keep", "omit", "clear"])
def test_unmapped_minor_from_clear_review_does_not_start_repair(scenes, tmp_path, response):
    video, adapter, _ = scenes
    approve_style(video)
    minor = dict(defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000"), code="cosmetic")
    adapter.judge.defects = lambda _: [minor]
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    shown = invoke("gate", "show", video.name, "g3")
    assert "Cross-review: clear" in shown
    assert "Minor defect: [minor] cosmetic" in shown
    original = show_gate(video.parents[1], video.name, "g3").revision
    final = video / "artifacts/final/final.mp4"
    retime_first_cut(final, tmp_path)
    if response != "clear":
        adapter.judge.cannot_judge = [{"item": "visual-review", "reason": "00:02.000 has no verified scene"}]
    adapter.judge.defects = lambda _: [minor] if response == "keep" else []

    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    shown = invoke("gate", "show", video.name, "g3")
    revision = show_gate(video.parents[1], video.name, "g3").revision
    assert revision != original
    assert "Review rounds: 0/4" in shown
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]
    if response == "clear":
        assert "Unmapped previous defect" not in shown
        invoke("approve", video.name, "g3", revision)
    else:
        assert "cannot_judge" in shown
        assert "Unmapped previous defect (still unresolved): [minor] cosmetic" in shown
        assert "--accept-defects" in invoke("approve", video.name, "g3", revision, success=False)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("mapped", "must mark each previous defect open or resolved"),
        ("no-cannot-judge", "Cannot identify a unique repair scene"),
        ("forged-anchor", "must quote 00:00.000"),
        ("new-defect", "Cannot identify a unique repair scene"),
        ("unrelated-omission", "must mark each previous defect open or resolved: 'bad-frame'"),
    ],
)
def test_unmapped_history_does_not_excuse_other_review_errors(scenes, tmp_path, case, message):
    video, adapter, pack = scenes
    approve_style(video)
    if case == "unrelated-omission":
        allow_final_repair(pack)
    problem = dict(
        defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000"),
        suggestion="Keep the water outside the glass.",
    )

    def previous(_):
        if case != "unrelated-omission":
            return [problem]
        snapshot = Path(adapter.judge.calls[-1]["inputs"]["evidence"])
        return [problem, first_subtitle_defect(snapshot)]

    adapter.judge.defects = previous
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "no_progress" in invoke("gate", "show", video.name, "g3")
    artwork = list(adapter.drawn)
    if case == "mapped":
        with (pack / "video-rubric.md").open("a") as rubric:
            rubric.write("\nInspect the handoff between scenes again.\n")
    else:
        retime_first_cut(video / "artifacts/final/final.mp4", tmp_path)
    adapter.judge.cannot_judge = (
        []
        if case == "no-cannot-judge"
        else [{"item": "visual-review", "reason": "Inspect the missing scene."}]
    )
    response = {
        "no-cannot-judge": [problem],
        "forged-anchor": [dict(problem, location="tile:1:1")],
        "new-defect": [dict(problem, code="misleading-image")],
    }.get(case, [])
    adapter.judge.defects = lambda _: response
    assert message in invoke("tick", video.name, success=False)
    assert adapter.drawn == artwork


@pytest.mark.parametrize("change", ["retime", "evidence", "unchanged"])
def test_retry_draw_requires_the_reviewed_media(scenes, tmp_path, monkeypatch, change):
    video, adapter, _ = scenes
    set_max_retries(video.parents[1], 1)
    approve_style(video)
    problem = defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000")
    adapter.judge.defects = lambda number: [dict(problem, status="open" if number == 1 else "resolved")]
    run = adapter.run

    def fail_repair(model, prompt, *args, **kwargs):
        if model == "gpt-6.2-sol" and "Use a blue image." in prompt:
            return 7
        return run(model, prompt, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "run", fail_repair)
        assert "exited with status 7" in invoke("tick", video.name, success=False)
    artifacts = video / "artifacts"
    final = artifacts / "final/final.mp4"
    if change == "unchanged":
        assert "Waiting for gate 'g3'" in invoke("tick", video.name)
        assert adapter.drawn == ["scene-001", "scene-002", "scene-003", "scene-002"]
        assert "Cross-review: clear" in invoke("gate", "show", video.name, "g3")
        return
    if change == "retime":
        retime_first_cut(final, tmp_path)
    else:
        with (artifacts / "extract/evidence/subtitles.srt").open("a") as stream:
            stream.write("\n")
    edited = sha256(final.read_bytes()).digest()
    if change == "evidence":
        blocked = invoke("tick", video.name, "--retry-item", "draw[scene-002]", success=False)
        assert "Cannot retry draw[scene-002]" in blocked
    else:
        assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]
    assert "Cannot retry" in invoke("tick", video.name, "--retry-item", "draw[scene-002]", success=False)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert sha256(final.read_bytes()).digest() == edited
    assert len(adapter.judge.calls) == 1
    gate = invoke("gate", "show", video.name, "g3")
    assert "nothing to approve" in gate
    revision = show_gate(video.parents[1], video.name, "g3").revision
    denied = invoke(
        "approve", video.name, "g3", revision, "--accept-defects", "--reason", "Checked.", success=False
    )
    assert "nothing to approve" in denied
    invoke("reject", video.name, "g3", revision, "--note", "Reassemble and review.")
    adapter.judge.defects = lambda number: []
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "Cross-review: clear" in invoke("gate", "show", video.name, "g3")


@pytest.mark.parametrize("code", ["bad-frame", "misleading-image"])
def test_cross_review_repairs_only_the_second_drawing_and_clip(scenes, attempts, code):
    video, adapter, _ = scenes
    approve_style(video)
    problem = defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000")
    problem["code"] = code
    adapter.judge.defects = lambda number: [dict(problem, status="open" if number == 1 else "resolved")]
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003", "scene-002"]
    assert attempts.read_text().splitlines() == ["#ff0000", "#00ff00", "#0000ff", "#0088ff"]
    assert len(adapter.judge.calls) == 2
    shown = invoke("gate", "show", video.name, "g3")
    assert "Cross-review: clear" in shown
    assert "Review rounds: 1/4, reviews: 2/5" in shown


def test_cross_review_rejects_a_drawing_from_another_scene(scenes):
    video, adapter, _ = scenes
    set_max_retries(video.parents[1], 0)
    approve_style(video)
    problem = defect(target="draw[scene-001]", location="tile:1:2", excerpt="00:02.000")
    problem["suggestion"] = "Use a yellow image."
    adapter.judge.defects = lambda number: [dict(problem, status="open" if number == 1 else "resolved")]

    failed = invoke("tick", video.name, success=False)
    assert "00:02.000" in failed
    assert "draw[scene-002]" in failed
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "waiting for the owner" in invoke("gate", "show", video.name, "g3")
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]


def test_two_scene_repairs_preserve_earlier_approvals_and_freeze_reviewed_short(scenes, attempts, muxes):
    video, adapter, _ = scenes
    approve_style(video)
    state = video / "state.json"
    before = json.loads(state.read_bytes())["gates"]
    first = defect(target="draw[scene-001]")
    first["suggestion"] = "Use a yellow image."
    second = defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000")

    def review(number):
        status = "open" if number == 1 else "resolved"
        return [dict(first, status=status), dict(second, status=status)]

    adapter.judge.defects = review
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    shown = invoke("gate", "show", video.name, "g3")
    assert "Cross-review: clear" in shown
    assert "Review rounds: 1/4, reviews: 2/5, agent runs: 4/12" in shown
    revision = shown.split("Revision: ")[1].splitlines()[0]
    final = video / "artifacts/final/final.mp4"
    pixels = decode(final, "-vf", "crop=2:2:540:790")
    # Sample each scene's center; allow for RGB conversion through the encoded video.
    rgb_bytes = 3
    frame_bytes = 2 * 2 * rgb_bytes
    for frame, color in [(30, (255, 255, 0)), (90, (0, 136, 255)), (150, (0, 0, 255))]:
        start = frame * frame_bytes
        assert tuple(pixels[start : start + rgb_bytes]) == pytest.approx(color, abs=40)
    reviewed = sha256(final.read_bytes()).digest()

    invoke("approve", video.name, "g3", revision)
    assert "is complete" in invoke("tick", video.name)
    after = json.loads(state.read_bytes())["gates"]
    for gate in ("g2", "style"):
        assert after[gate]["approved_revision"] == before[gate]["approved_revision"]
    assert after["g3"]["approved_revision"] == revision
    assert f"Revision: {revision}" in invoke("gate", "show", video.name, "g3")
    assert sha256(final.read_bytes()).digest() == reviewed
    assert Counter(adapter.drawn) == {"scene-001": 2, "scene-002": 2, "scene-003": 1}
    assert Counter(attempts.read_text().splitlines()) == Counter(
        ["#ff0000", "#00ff00", "#0000ff", "#ffff00", "#0088ff"]
    )
    assert muxes.read_text().splitlines() == ["final.mp4", "final.mp4"]
    assert len(adapter.judge.calls) == 2


def test_unresolved_blocker_prevents_ordinary_g3_approval(scenes):
    video, adapter, _ = scenes
    approve_style(video)
    problem = defect(target="draw[scene-002]", location="tile:1:2", excerpt="00:02.000")
    adapter.judge.defects = lambda number: [dict(problem, code="misleading-image")]
    invoke("tick", video.name)
    shown = invoke("gate", "show", video.name, "g3")
    assert "Blocking defect: [blocker] misleading-image" in shown
    assert "no_progress" in shown
    revision = show_gate(video.parents[1], video.name, "g3").revision
    assert "--accept-defects" in invoke("approve", video.name, "g3", revision, success=False)


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        (["-f", "mov"], "expected mp4 content"),
        (["-aspect", "16:9"], "display aspect ratio is 16:9"),
        (["-an"], "no audio stream"),
        (["-stream_loop", "15"], "exceeds 90"),
    ],
)
def test_builtin_rejects_damaged_staged_final_before_review(scenes, options, reason):
    video, adapter, pack = scenes
    approve_style(video)
    # Simulate a muxer regression after speech verification but before promotion.
    args = ["ffmpeg", "-v", "error"]
    if options[0] == "-stream_loop":
        args += options
        options = ["-t", "90.5"]
    args += ["-i", "final.mp4", "-c", "copy", *options, "damaged.mp4"]
    with (pack / "short_assemble.py").open("a") as script:
        script.write(
            "\nstaging = Path(os.environ['REEL_STAGING'])\n"
            f"subprocess.run({args!r}, cwd=staging, shell=False, check=True)\n"
            "(staging / 'damaged.mp4').replace(staging / 'final.mp4')\n"
        )
    failed = invoke("tick", video.name, success=False)
    assert reason in failed
    assert not (video / "artifacts/final/final.mp4").exists()
    assert not adapter.judge.calls


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("items.reverse()", "does not match the timed scene order"),
        ("items[-1]['data']['frames'] += 1", "differs from the approved caption plan"),
    ],
)
def test_final_blocks_inconsistent_clip_collection(scenes, damage, reason):
    video, adapter, pack = scenes
    approve_style(video)
    with (pack / "scenes.py").open("a") as script:
        script.write(
            "\nif __name__ == '__main__' and sys.argv[1:] == ['collect']:\n"
            "    output = Path(os.environ['REEL_STAGING'], 'render.json')\n"
            "    items = json.loads(output.read_bytes())\n"
            f"    {damage}\n"
            "    output.write_bytes(compact(items))\n"
        )
    assert reason in invoke("tick", video.name, success=False)
    assert not (video / "artifacts/final/final.mp4").exists()
    assert not adapter.judge.calls


@pytest.mark.parametrize(
    ("intervals", "expected"),
    [
        ([(2, 0, 2), (10, 0, 8), (2, 0, 2)], 14),
        ([(10, 0, 8), (1, 0, 1), (10, 0, 8)], 21),
    ],
)
@pytest.mark.parametrize("scenes", ["concat-only"], indirect=True)
def test_short_clips_keep_every_frame_at_concat_boundaries(scenes, intervals, expected):
    video, _, _ = scenes
    # Review these intervals before rendering instead of tampering with approved timing.
    plan = video / "artifacts/plan"
    scenes_data = json.loads((plan / "scenes.json").read_bytes())
    cues = []
    first = 0
    for index, (item, (frames, on, off)) in enumerate(zip(scenes_data, intervals, strict=True), 1):
        item["data"].update(start_ms=first * 1000 // 30, end_ms=(first + frames) * 1000 // 30)
        start, stop = ((first + offset) * 1000 // 30 for offset in (on, off))
        cues.append(f"{index}\n00:00:00,{start:03} --> 00:00:00,{stop:03}\n{item['data']['caption']}\n")
        first += frames
    (plan / "scenes.json").write_text(json.dumps(scenes_data))
    (plan / "captions.srt").write_text("\n".join(cues))
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    approve_style(video)
    assert "is complete" in invoke("tick", video.name)
    probe = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "stream=time_base:frame=pts",
                "-of",
                "json",
                "final.mp4",
            ],
            cwd=video / "artifacts/final",
            shell=False,
        )
    )
    assert probe["streams"][0]["time_base"] == "1/30"
    assert len(probe["frames"]) == expected
    assert [frame["pts"] for frame in probe["frames"]] == list(range(expected))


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
        ("caption", "Nước\ufffeđá", "not allowed in SVG"),
        ("caption", "Nước\uffffđá", "not allowed in SVG"),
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
        "layers": [["#abcdef", "M 0 0 L 10 10 L 0 10 Z"]],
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
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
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
    item["data"]["layout"] = {
        "width": 1080,
        "height": 1920,
        "art_x": 40,
        "art_y": 290,
        "card_x": 60,
        "card_y": 1380,
        "card_width": 960,
        "card_height": 236,
        "radius": 48,
    }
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
def muxes(tmp_path):
    return tmp_path / "muxes"


@pytest.fixture
def attempts(tmp_path, monkeypatch, muxes):
    ffmpeg = shutil.which("ffmpeg")
    wrapper = tmp_path / "ffmpeg"
    log = tmp_path / "encodes"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        f"args = [{ffmpeg!r}, *sys.argv[1:]]\n"
        "if args[-1] == 'final.mp4':\n"
        f"    with Path({str(muxes)!r}).open('a') as stream: print(args[-1], file=stream)\n"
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
    assert "Waiting for gate 'g3'" in invoke("tick", video.name, *retry)
    assert clip(video, 1).read_bytes() == first
    assert clip(video, 2).is_file()
    assert clip(video, 3).is_file()
    assert attempts.read_text().splitlines() == ["#ff0000", "#00ff00", "#00ff00", "#0000ff"]
    assert adapter.drawn == ["scene-001", "scene-002", "scene-003"]


@pytest.mark.parametrize(
    ("count", "first_cue", "stage", "message"),
    [
        (3, "00:00:00,001 --> 00:00:00,002\nNước", "style", "no visible frame"),
        (3, "00:00:00,001 --> 00:00:01,001\nNước", "style", "inconsistent scene"),
        (3, "00:00:00,000 --> 00:00:00,100\nKhác", "style", "inconsistent scene"),
        (256, "00:00:00,000 --> 00:00:00,100\nNước", "prepare-scenes", "exceeds 1 MiB"),
    ],
)
def test_preflight_blocks_invalid_timing_and_uncollectable_plans(scenes, count, first_cue, stage, message):
    video, adapter, pack = scenes
    # Replace only the test channel's plan output, before style binds it to the new revision.
    items = []
    cues = []
    for index in range(count):
        start = index * 100
        data = {"start_ms": start, "end_ms": start + 100, "caption": "Nước"}
        items.append({"id": f"scene-{index + 1:03}", "data": data})
        stamps = [f"00:00:{ms // 1000:02},{ms % 1000:03}" for ms in (start, start + 100)]
        caption = f"{' --> '.join(stamps)}\nNước" if index else first_cue
        cues.append(f"{index + 1}\n{caption}\n")
    srt = "\n".join(cues)
    beats = dict.fromkeys(("hook", "mechanism", "payoff"), "Nước")
    with (pack / "short_captions.py").open("a") as script:
        script.write(
            "\nstage = Path(os.environ['REEL_STAGING'])\n"
            f"(stage / 'scenes.json').write_text({json.dumps(items)!r})\n"
            f"(stage / 'captions.srt').write_text({srt!r})\n"
            f"(stage / 'beats.json').write_text({json.dumps(beats)!r})\n"
        )
    if stage == "prepare-scenes":
        assert "Waiting for gate 'style'" in invoke("tick", video.name)
        approve_style(video)
    failed = invoke("tick", video.name, success=False)
    assert f"Stage '{stage}' failed" in failed
    assert message in failed
    assert not adapter.drawn
