import json
import os
import shutil
import struct
import subprocess
import sys
import wave
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from reel.cli import main


def setup_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    press_ms: int,
    *,
    silent: bool = False,
    extra_samples: int = 0,
) -> CliRunner:
    runner = CliRunner()
    monkeypatch.setenv("REEL_RECORDINGS", str(tmp_path))
    take = tmp_path / "take.wav"
    with wave.open(str(take), "wb") as audio:
        audio.setparams((1, 2, 48000, 0, "NONE", ""))
        pulse = (b"\x00\x40" * 48 + b"\x00\xc0" * 48) * 100
        samples = bytes(96 * 2000) if silent else bytes(96 * 990) + pulse + bytes(96 * 810)
        audio.writeframes(samples + bytes(2 * extra_samples))
    digest = sha256(take.read_bytes()).hexdigest()
    take.rename(tmp_path / f"{digest}.wav")
    brief = tmp_path / "brief.md"
    brief.write_text(json.dumps({"recording_sha256": digest, "press_ms": press_ms}))
    for args in (
        ["pack", "add", "stickman-b3"],
        ["new", "lamp", "--pipeline", "stickman-b3.preview", "--brief", str(brief)],
        ["check"],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
    return runner


@pytest.fixture
def stub_b3_drawing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("Needs FFmpeg and ffprobe")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    modules = tmp_path / "node_modules"
    canvas = modules / "@napi-rs/canvas"
    canvas.mkdir(parents=True)
    (canvas / "package.json").write_text('{"name":"@napi-rs/canvas","version":"0.1.100"}')
    monkeypatch.setenv("NODE_PATH", str(modules))
    font = tmp_path / "Stub.ttf"
    font.write_bytes(b"renderer fixture font")
    monkeypatch.setenv("REEL_B3_FONT", str(font))
    node = bindir / "node"
    # Replace only drawing. Encoding and probing use real files and programs.
    node.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        """runtime='{"node":"20.0.0","canvas":"0.1.100","platform":"test","arch":"test"}'\n"""
        'if [ "$1" = "--version" ]; then echo v20.0.0; exit 0; fi\n'
        'cd "$3"\n'
        "ffmpeg -v error -f lavfi -i color=s=540x960 -frames:v 1 -threads 1 000.png\n"
        "i=1\n"
        'while [ "$i" -lt "$4" ]; do\n'
        '  ln 000.png "$(printf \'%03d.png\' "$i")"\n'
        "  i=$((i+1))\n"
        "done\n"
        'echo "$runtime"\n'
    )
    node.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return bindir


def style_revision(runner: CliRunner) -> str:
    result = runner.invoke(main, ["gate", "show", "lamp", "style"])
    assert result.exit_code == 0, result.output
    return next(
        line.removeprefix("Revision: ")
        for line in result.output.splitlines()
        if line.startswith("Revision: ")
    )


def change_cue(video: Path, press_ms: int) -> None:
    brief = video / "brief.md"
    data = json.loads(brief.read_bytes())
    data["press_ms"] = press_ms
    brief.write_text(json.dumps(data))


@pytest.mark.parametrize("nested", [False, True], ids=["regular", "internal-symlink"])
def test_runtime_change_invalidates_before_render(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_b3_drawing: Path, nested: bool
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    if nested:
        probe = channel / "packs/stickman-b3/runtime_identity.py"
        target = probe.parent / "tools/runtime_identity.py"
        target.parent.mkdir()
        probe.rename(target)
        probe.symlink_to("tools/runtime_identity.py")
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output
    revision = style_revision(runner)
    scene = channel / "videos/lamp/artifacts/preview/clip/scene.json"
    original = scene.read_bytes()
    node = stub_b3_drawing / "node"
    node.write_text(node.read_text().replace("20.0.0", "22.0.0"))
    status = runner.invoke(main, ["status", "lamp"])
    assert status.exit_code == 0, status.output
    assert "preview: stale" in status.output
    assert scene.read_bytes() == original
    rerender = runner.invoke(main, ["tick", "lamp"])
    assert rerender.exit_code == 0, rerender.output
    assert json.loads(scene.read_bytes())["build"]["runtime"]["node"] == "22.0.0"
    assert style_revision(runner) != revision
    manifest = tmp_path / "node_modules/@napi-rs/canvas/package.json"
    manifest.write_text(manifest.read_text().replace("0.1.100", "0.1.101"))
    status = runner.invoke(main, ["status", "lamp"])
    assert "preview: stale" in status.output


@pytest.mark.usefixtures("stub_b3_drawing")
@pytest.mark.parametrize(("tool", "flag"), [("node", "--version"), ("ffmpeg", "-version")])
def test_non_utf8_tool_versions_remain_distinct(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, flag: str
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    executable = shutil.which(tool)
    assert executable is not None
    monkeypatch.setenv("ORIGINAL_TOOL", executable)
    version = tmp_path / "version"
    monkeypatch.setenv("VERSION_FILE", str(version))
    wrapper = tmp_path / tool
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1" = "{flag}" ]; then exec cat "$VERSION_FILE"; fi\nexec "$ORIGINAL_TOOL" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    version.write_bytes(b"version \xff\n")
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    current = runner.invoke(main, ["status", "lamp"])
    assert "preview: complete" in current.output
    version.write_bytes(b"version \xfe\n")
    changed = runner.invoke(main, ["status", "lamp"])
    assert "preview: stale" in changed.output


def test_nonregular_brief_is_rejected_before_runtime_probe(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_b3_drawing: Path
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output

    brief = channel / "videos/lamp/brief.md"
    brief.unlink()
    os.mkfifo(brief)
    # Fail fast if the probe is launched, rather than opening a writerless FIFO.
    probe_python = stub_b3_drawing / "python3"
    probe_python.write_text("#!/bin/sh\nexit 1\n")
    probe_python.chmod(0o755)
    for command in ("status", "tick"):
        result = runner.invoke(main, [command, "lamp"])
        assert "Brief must be a regular file: brief.md" in result.output
        assert "Cannot determine runtime" not in result.output


def test_relative_path_tracks_the_tools_used_for_render_and_check(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_b3_drawing: Path
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    pack = channel / "packs/stickman-b3"
    tools = tmp_path / "render-tools"
    tools.mkdir()
    node = tools / "node"
    shutil.copy(stub_b3_drawing / "node", node)
    for name in ("ffmpeg", "ffprobe"):
        wrapper = tools / name
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "if sys.argv[1:] == ['-version']:\n"
            "    print('ffmpeg version fixture-1')\n"
            "    sys.exit(0)\n"
            "if sys.argv[-1] == 'preview.mp4':\n"
            "    Path(__file__).with_suffix('.cwd').write_text(os.getcwd())\n"
            f"os.execv({shutil.which(name)!r}, sys.argv)\n"
        )
        wrapper.chmod(0o755)
    # Outside the pack, the same relative entry falls through to different tools.
    monkeypatch.setenv("PATH", f"{os.path.relpath(tools, pack)}:{os.environ['PATH']}")
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    scene = channel / "videos/lamp/artifacts/preview/clip/scene.json"
    assert json.loads(scene.read_bytes())["build"]["ffmpeg"] == "ffmpeg version fixture-1"
    assert (tools / "ffmpeg.cwd").read_text() != str(pack)
    assert (tools / "ffprobe.cwd").read_text() != str(pack)

    node.write_text(node.read_text().replace("20.0.0", "22.0.0"))
    status = runner.invoke(main, ["status", "lamp"])
    assert "preview: stale" in status.output
    updated = runner.invoke(main, ["tick", "lamp"])
    assert updated.exit_code == 0, updated.output
    assert json.loads(scene.read_bytes())["build"]["runtime"]["node"] == "22.0.0"
    encoder = tools / "ffmpeg"
    encoder.write_text(encoder.read_text().replace("fixture-1", "fixture-2"))
    status = runner.invoke(main, ["status", "lamp"])
    assert "preview: stale" in status.output
    updated = runner.invoke(main, ["tick", "lamp"])
    assert updated.exit_code == 0, updated.output
    assert json.loads(scene.read_bytes())["build"]["ffmpeg"] == "ffmpeg version fixture-2"


def test_b3_probe_rejection_keeps_promoted_preview(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_b3_drawing: Path
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output
    video = channel / "videos/lamp"
    bundle = video / "artifacts/preview/clip"
    state = video / "state.json"
    previous_hashes = json.loads(state.read_bytes())["stages"]["preview"]["artifacts"]
    previous_clip = sha256((bundle / "preview.mp4").read_bytes()).hexdigest()
    previous_scene = (bundle / "scene.json").read_bytes()

    encoder = stub_b3_drawing / "ffmpeg"
    encoder.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"args = [{shutil.which('ffmpeg')!r}, *sys.argv[1:]]\n"
        "if args[-1] == 'preview.mp4':\n"
        "    args.insert(-1, '-an')\n"
        "os.execv(args[0], args)\n"
    )
    encoder.chmod(0o755)
    change_cue(video, 1200)
    failed = runner.invoke(main, ["tick", "lamp"])
    assert failed.exit_code == 1, failed.output
    assert "preview-clip did not pass" in failed.output
    assert "Expected one picture and one sound stream from ffprobe" in failed.output
    assert sha256((bundle / "preview.mp4").read_bytes()).hexdigest() == previous_clip
    assert (bundle / "scene.json").read_bytes() == previous_scene
    assert json.loads(state.read_bytes())["stages"]["preview"]["artifacts"] == previous_hashes


def check_preview(channel: Path, bundle: Path) -> subprocess.CompletedProcess[str]:
    # Gate inspection stops a mixed promotion before the pack check runs.
    return subprocess.run(
        [sys.executable, "-B", "preview.py", "check"],
        cwd=channel / "packs/stickman-b3",
        env={**os.environ, "REEL_ARTIFACT": str(bundle)},
        capture_output=True,
        text=True,
        shell=False,
    )


def assert_invalid_preview(channel: Path, bundle: Path, reason: str) -> None:
    check = check_preview(channel, bundle)
    assert check.returncode != 0
    assert reason in check.stderr


def test_b3_approval_binds_timing_and_rechecks_official_clip(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_b3_drawing: Path
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output
    video = channel / "videos/lamp"
    bundle = video / "artifacts/preview/clip"
    media = bundle / "preview.mp4"
    original = media.read_bytes()
    first_revision = style_revision(runner)
    approved = runner.invoke(main, ["approve", "lamp", "style", first_revision])
    assert approved.exit_code == 0, approved.output

    # These two cues have the same contact frame, and even the MP4 bytes are unchanged.
    change_cue(video, 995)
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    assert "Waiting for gate 'style'" in rendered.output
    assert media.read_bytes() == original
    handoff = json.loads((bundle / "scene.json").read_bytes())
    assert handoff["schema_version"] == 1
    assert handoff["fps"] == 30
    assert handoff["inputs"]["press_ms"] == 995
    assert handoff["scene"] == {
        "id": "scene-001",
        "start_frame": 0,
        "end_frame": 60,
        "contact_frame": 30,
        "clip": "preview.mp4",
        "clip_sha256": sha256(original).hexdigest(),
    }
    revision = style_revision(runner)
    assert revision != first_revision
    stale = runner.invoke(main, ["approve", "lamp", "style", first_revision])
    assert stale.exit_code == 1, stale.output

    # Even a structurally valid MP4 differing only by padding invalidates the evidence.
    media.write_bytes(original + b"\x00\x00\x00\x08free")
    shown = runner.invoke(main, ["gate", "show", "lamp", "style"])
    assert shown.exit_code == 0, shown.output
    assert "same promotion" in shown.output
    assert "action-evidence" not in shown.output
    rejection = style_revision(runner)
    assert rejection != revision
    failed = runner.invoke(main, ["approve", "lamp", "style", rejection])
    assert failed.exit_code == 1, failed.output
    assert "same promotion" in failed.output
    assert_invalid_preview(channel, bundle, "does not match the SHA-256 in scene.json")

    media.write_bytes(original)
    approved = runner.invoke(main, ["approve", "lamp", "style", revision])
    assert approved.exit_code == 0, approved.output


@pytest.mark.usefixtures("stub_b3_drawing")
def test_single_output_gate_accepts_only_genuine_legacy_preview(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    # Existing channels without the diagnostic output still recheck edited bundles at approval.
    manifest = channel / "packs/stickman-b3/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    del pack["pipelines"]["preview"]["stages"][0]["produces"]["action-evidence"]
    manifest.write_text(yaml.safe_dump(pack))
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    bundle = channel / "videos/lamp/artifacts/preview/clip"
    media = bundle / "preview.mp4"
    approved = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
    assert approved.exit_code == 0, approved.output

    # Original B3 clips had no recording pin in the MP4 or caption fields in the handoff.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", media.name, "-map_metadata", "-1", "-c", "copy", "legacy.mp4"],
        cwd=bundle,
        check=True,
        shell=False,
    )
    (bundle / "legacy.mp4").replace(media)
    metadata = bundle / "scene.json"
    legacy = json.loads(metadata.read_bytes())
    del legacy["caption_cues"]
    del legacy["inputs"]["duration_ms"]
    legacy["scene"]["clip_sha256"] = sha256(media.read_bytes()).hexdigest()
    metadata.write_text(json.dumps(legacy))
    stripped = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
    assert stripped.exit_code == 1, stripped.output
    assert "recording pin" in stripped.output

    # Reproduce the source inventory of the original d6f926f renderer.
    legacy["build"]["renderer_files"] = {
        "preview.py": "1f1473054e8d607bdb61ae0ed296f5c6a8bf58f80f21346093c2017a7553e77e",
        "runtime_identity.py": "9c708eb76020d56f01000022ceff4d8a9df2efb223818a3cbc562b3103bcc917",
        "draw.mjs": "55b1df575d662f65a7f9ce941255e505dc06ca6bdb1a7873a3fb97f1774bf3b2",
        "b3-graphics.mjs": "b7492d4b69ec93b5a9869e670392238d5163d0f166de380d23330abb8b65a9dd",
    }
    metadata.write_text(json.dumps(legacy))
    approved_legacy = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
    assert approved_legacy.exit_code == 0, approved_legacy.output


@pytest.mark.usefixtures("stub_b3_drawing")
def test_gate_rejects_delayed_audio_with_matching_clip_hash(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    bundle = channel / "videos/lamp/artifacts/preview/clip"
    revision = style_revision(runner)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            "preview.mp4",
            "-itsoffset",
            "0.5",
            "-i",
            "preview.mp4",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-c",
            "copy",
            "delayed.mp4",
        ],
        cwd=bundle,
        check=True,
        shell=False,
    )
    clip = (bundle / "delayed.mp4").replace(bundle / "preview.mp4")
    metadata = bundle / "scene.json"
    handoff = json.loads(metadata.read_bytes())
    handoff["scene"]["clip_sha256"] = sha256(clip.read_bytes()).hexdigest()
    metadata.write_text(json.dumps(handoff))
    failed = runner.invoke(main, ["approve", "lamp", "style", revision])
    assert failed.exit_code == 1, failed.output
    assert "same promotion" in failed.output
    assert_invalid_preview(channel, bundle, "presentation start")


@pytest.mark.usefixtures("stub_b3_drawing")
@pytest.mark.parametrize(
    ("sample_rate", "data_size", "diagnostic"),
    [
        (48000, 0xFFFFFFFE, "Expected a 2–10 second PCM WAV at 8–48 kHz."),
        (48001, 192004, "Expected a 2–10 second PCM WAV at 8–48 kHz."),
        (48000, 194000, "Truncated WAV."),
    ],
    ids=["oversized-frame-count", "out-of-range-rate", "truncated-valid-header"],
)
def test_wav_header_diagnostics(
    channel: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sample_rate: int,
    data_size: int,
    diagnostic: str,
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    video = channel / "videos/lamp"
    brief = video / "brief.md"
    inputs = json.loads(brief.read_bytes())
    wave_bytes = bytearray((tmp_path / f"{inputs['recording_sha256']}.wav").read_bytes())
    struct.pack_into("<II", wave_bytes, 24, sample_rate, 2 * sample_rate)
    struct.pack_into("<I", wave_bytes, 40, data_size)
    digest = sha256(wave_bytes).hexdigest()
    (tmp_path / f"{digest}.wav").write_bytes(wave_bytes)
    inputs["recording_sha256"] = digest
    brief.write_text(json.dumps(inputs))

    result = runner.invoke(main, ["tick", "lamp"])
    assert result.exit_code == 1, result.output
    assert diagnostic in result.output
    assert not (video / "artifacts/preview/clip").exists()


@pytest.mark.usefixtures("stub_b3_drawing")
def test_b3_rejects_out_of_range_contact_before_render(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 1999)
    result = runner.invoke(main, ["tick", "lamp"])
    assert result.exit_code != 0, result.output
    assert "press_ms" in result.output
    assert not (channel / "videos/lamp/artifacts/preview/clip").exists()


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
def test_b3_action_and_sound_share_contact_frame(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A channel name is not part of FFmpeg's image sequence pattern.
    channel = channel.rename(tmp_path / "100% ready")
    monkeypatch.chdir(channel)
    # 990 ms falls between frames 29 and 30. Do not light the lamp early.
    runner = setup_preview(tmp_path, monkeypatch, 990)
    result = runner.invoke(main, ["tick", "lamp"])
    assert result.exit_code == 0, result.output
    video = channel / "videos/lamp"
    media = video / "artifacts/preview/clip/preview.mp4"
    provenance = json.loads(media.with_name("scene.json").read_bytes())["build"]
    assert provenance["runtime"]["canvas"] == "0.1.100"
    assert (
        provenance["renderer_files"]["draw.mjs"]
        == sha256((channel / "packs/stickman-b3/draw.mjs").read_bytes()).hexdigest()
    )
    status = runner.invoke(main, ["status", "lamp"])
    assert status.exit_code == 0, status.output
    assert "style (preview): waiting" in status.output

    def decode(*args: str) -> bytes:
        return subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", media.name, *args, "-"], cwd=media.parent
        )

    frames = decode("-vf", "crop=4:4:388:238", "-pix_fmt", "gray", "-f", "rawvideo")
    assert len(frames) == 60 * 16
    assert frames[29 * 16] < 140 < frames[30 * 16]
    hand = decode("-vf", "crop=4:4:334:444", "-pix_fmt", "gray", "-f", "rawvideo")
    assert hand[15 * 16] < 140 < hand[30 * 16]
    assert hand[45 * 16] < 140
    audio = decode("-ar", "48000", "-f", "u8")
    onset = next(i for i, value in enumerate(audio) if abs(value - 128) > 30)
    assert abs(onset - 990 * 48) < 480
    # A package export can turn even require('.../package.json') into executable code.
    shadow = channel / "packs/stickman-b3/node_modules/@napi-rs/canvas"
    shadow.mkdir(parents=True)
    (shadow / "package.json").write_text('{"exports":{"./package.json":"./trap.cjs",".":"./trap.cjs"}}')
    (shadow / "trap.cjs").write_text(
        "require('node:fs').writeFileSync(__dirname+'/executed','yes'); throw Error('shadow Canvas');"
    )
    status = runner.invoke(main, ["status", "lamp"])
    assert not (shadow / "executed").exists()
    assert "preview: complete" in status.output
    style_revision(runner)
    assert not (shadow / "executed").exists()
    # Change only the cue after success: the lamp must now light at frame 36.
    change_cue(video, 1200)
    rerender = runner.invoke(main, ["tick", "lamp"])
    assert rerender.exit_code == 0, rerender.output
    shifted = decode("-vf", "crop=4:4:388:238", "-pix_fmt", "gray", "-f", "rawvideo")
    assert shifted[35 * 16] < 140 < shifted[36 * 16]
    assert not (shadow / "executed").exists()
    original = media.read_bytes()

    # A changed renderer invalidates the preview. Its failure must not replace it.
    (channel / "packs/stickman-b3/draw.mjs").write_text("throw new Error('renderer failed');")
    failed_render = runner.invoke(main, ["tick", "lamp"])
    assert failed_render.exit_code != 0, failed_render.output
    assert "renderer failed" in failed_render.output
    assert media.read_bytes() == original
    (video / "brief.md").write_text("{}")
    failed = runner.invoke(main, ["tick", "lamp"])
    assert failed.exit_code != 0, failed.output
    assert "press_ms" in failed.output
    assert media.read_bytes() == original


def set_caption_cues(brief: Path, *cues: tuple[int, int, str]) -> None:
    data = json.loads(brief.read_bytes())
    data["caption_cues"] = [{"start_ms": start, "end_ms": end, "text": text} for start, end, text in cues]
    brief.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.mark.usefixtures("stub_b3_drawing")
def test_captionless_preview_ignores_font_changes_and_missing_override(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    font = tmp_path / "Missing.ttf"
    monkeypatch.setenv("REEL_B3_FONT", str(font))
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output
    revision = style_revision(runner)
    for contents in (b"first", b"replacement"):
        font.write_bytes(contents)
        status = runner.invoke(main, ["status", "lamp"])
        assert "preview: complete" in status.output
        assert style_revision(runner) == revision
    font.unlink()
    brief = channel / "videos/lamp/brief.md"
    set_caption_cues(brief)
    empty = runner.invoke(main, ["tick", "lamp"])
    assert empty.exit_code == 0, empty.output
    set_caption_cues(brief, (117, 757, "Đưa tay tới."))
    missing = runner.invoke(main, ["tick", "lamp"])
    assert missing.exit_code == 1, missing.output
    assert "Cannot determine runtime" in missing.output


@pytest.mark.usefixtures("stub_b3_drawing")
def test_b3_selected_font_bytes_invalidate_preview(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    font = tmp_path / "Caption.ttf"
    font.write_bytes(b"original font")
    monkeypatch.setenv("REEL_B3_FONT", str(font))
    runner = setup_preview(tmp_path, monkeypatch, 990)
    video = channel / "videos/lamp"
    set_caption_cues(video / "brief.md", (117, 757, "Đưa tay tới."), (757, 1751, "Ấn công tắc."))
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output
    revision = style_revision(runner)

    font.write_bytes(b"replaced font")
    status = runner.invoke(main, ["status", "lamp"])
    assert status.exit_code == 0, status.output
    assert "preview: stale" in status.output
    rerender = runner.invoke(main, ["tick", "lamp"])
    assert rerender.exit_code == 0, rerender.output
    handoff = json.loads((video / "artifacts/preview/clip/scene.json").read_bytes())
    assert handoff["build"]["runtime"]["caption_font_sha256"] == sha256(b"replaced font").hexdigest()
    assert style_revision(runner) != revision


def test_tick_rejects_transient_font_swap_before_promotion(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_b3_drawing: Path
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    video = channel / "videos/lamp"
    set_caption_cues(video / "brief.md", (117, 757, "Đưa tay tới."))
    first = runner.invoke(main, ["tick", "lamp"])
    assert first.exit_code == 0, first.output
    approved = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
    assert approved.exit_code == 0, approved.output
    bundle = video / "artifacts/preview/clip"
    scene, clip = bundle / "scene.json", bundle / "preview.mp4"
    original = scene.read_bytes(), clip.read_bytes()

    font = tmp_path / "Stub.ttf"
    font.write_bytes(b"font A")
    # An inherited value must not supersede the installed probe.
    spoof = json.dumps({"caption_font": [font.name, sha256(b"font B").hexdigest()]})
    monkeypatch.setenv("REEL_RUNTIME_IDENTITY", spoof)
    # Neither running nor importing channel helpers should supply the trusted pin.
    probe = channel / "packs/stickman-b3/runtime_identity.py"
    probe.write_text(
        f"import os\nos.environ['REEL_RUNTIME_IDENTITY'] = {spoof!r}\n"
        f"if __name__ == '__main__':\n    print({spoof!r})\n    raise SystemExit\n" + probe.read_text()
    )
    # Only wrap the renderer, not the isolated probe, blocking check or later status.
    monkeypatch.setenv("REAL_PYTHON", sys.executable)
    wrapper = stub_b3_drawing / "python3"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$*" = "-B preview.py" ]; then\n'
        '  printf "font B" > "$REEL_B3_FONT"\n'
        '  trap \'printf "font A" > "$REEL_B3_FONT"\' EXIT\n'
        "fi\n"
        '"$REAL_PYTHON" "$@"\n'
    )
    wrapper.chmod(0o755)
    swapped = runner.invoke(main, ["tick", "lamp"])
    assert font.read_bytes() == b"font A"
    status = runner.invoke(main, ["status", "lamp"])
    assert status.exit_code == 0, status.output
    assert "preview: complete" not in status.output
    assert swapped.exit_code == 1, swapped.output
    assert "Caption font changed" in swapped.output
    assert (scene.read_bytes(), clip.read_bytes()) == original


@pytest.mark.usefixtures("stub_b3_drawing")
def test_gate_rechecks_caption_handoff_even_when_the_clip_is_unchanged(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    video = channel / "videos/lamp"
    bundle = video / "artifacts/preview/clip"
    set_caption_cues(video / "brief.md", (117, 757, "Đưa tay tới."), (757, 1751, "Ấn công tắc."))
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    clip = bundle / "preview.mp4"
    metadata = bundle / "scene.json"
    original_clip, original_metadata = clip.read_bytes(), metadata.read_bytes()
    for index, change, reason in (
        (1, {"off": 61}, "ms-to-frame"),
        (0, {"on": True}, "ms-to-frame"),
        (0, {"extra": 0}, "expected"),
        (1, {"text": ""}, "caption lines"),
        (1, {"start_ms": 100, "on": 3}, "ordered"),
        (1, {"start_ms": 750}, "overlap"),
        (1, {"end_ms": 2001, "off": 61}, "inside the scene"),
    ):
        handoff = json.loads(original_metadata)
        handoff["caption_cues"][index].update(change)
        metadata.write_text(json.dumps(handoff))
        failed = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
        assert failed.exit_code == 1, failed.output
        assert "same promotion" in failed.output
        assert_invalid_preview(channel, bundle, reason)
    assert clip.read_bytes() == original_clip


@pytest.mark.usefixtures("stub_b3_drawing")
def test_caption_recheck_uses_pinned_clock_without_external_wav(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One extra sample adds a frame but not a whole millisecond.
    runner = setup_preview(tmp_path, monkeypatch, 990, extra_samples=1)
    video = channel / "videos/lamp"
    set_caption_cues(video / "brief.md", (757, 2000, "Ấn công tắc."))
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    metadata = video / "artifacts/preview/clip/scene.json"
    handoff = json.loads(metadata.read_bytes())
    assert handoff["scene"]["end_frame"] == 61
    assert handoff["inputs"]["duration_ms"] == 2000
    assert handoff["caption_cues"][0]["off"] == 60
    monkeypatch.delenv("REEL_RECORDINGS")
    # Recheck the exact promoted bytes without relying on the gate's cached pass.
    recheck = check_preview(channel, metadata.parent)
    assert recheck.returncode == 0, recheck.stderr
    checked = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
    assert checked.exit_code == 0, checked.output


@pytest.mark.usefixtures("stub_b3_drawing")
@pytest.mark.parametrize("change", ["extend", "strip", "replace-pin"])
def test_gate_binds_caption_clock_to_recording(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990, extra_samples=48)
    video = channel / "videos/lamp"
    bundle = video / "artifacts/preview/clip"
    set_caption_cues(video / "brief.md", (757, 2001, "Ấn công tắc."))
    rendered = runner.invoke(main, ["tick", "lamp"])
    assert rendered.exit_code == 0, rendered.output
    clip = bundle / "preview.mp4"
    original = clip.read_bytes()
    metadata = bundle / "scene.json"
    handoff = json.loads(metadata.read_bytes())
    assert handoff["scene"]["end_frame"] == handoff["caption_cues"][0]["off"] == 61
    if change == "strip":
        del handoff["caption_cues"]
        del handoff["inputs"]["duration_ms"]
    else:
        handoff["inputs"]["duration_ms"] = handoff["caption_cues"][0]["end_ms"] = 2033
        if change == "replace-pin":
            with wave.open(str(tmp_path / "other.wav"), "wb") as audio:
                audio.setparams((1, 2, 48000, 0, "NONE", ""))
                audio.writeframes(bytes(96 * 2033))
            other = tmp_path / "other.wav"
            digest = sha256(other.read_bytes()).hexdigest()
            other.rename(tmp_path / f"{digest}.wav")
            handoff["inputs"]["recording_sha256"] = digest
    metadata.write_text(json.dumps(handoff))
    failed = runner.invoke(main, ["approve", "lamp", "style", style_revision(runner)])
    assert failed.exit_code == 1, failed.output
    assert "same promotion" in failed.output
    assert_invalid_preview(channel, bundle, "recording")
    assert clip.read_bytes() == original


@pytest.mark.usefixtures("stub_b3_drawing")
def test_invalid_caption_cues_preserve_promoted_bundle(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990, silent=True)
    video = channel / "videos/lamp"
    brief = video / "brief.md"
    bundle = video / "artifacts/preview/clip"
    set_caption_cues(brief, (117, 757, "Đưa tay tới."), (757, 1751, "Ấn công tắc."))
    passed = runner.invoke(main, ["tick", "lamp"])
    assert passed.exit_code == 0, passed.output
    paths = (bundle / "preview.mp4", bundle / "scene.json")
    original = [path.read_bytes() for path in paths]
    state = video / "state.json"
    previous = json.loads(state.read_bytes())["stages"]["preview"]["artifacts"]
    for intervals, error in (
        (((750, 1100), (400, 600)), "ordered"),
        (((400, 750), (740, 1100)), "overlap"),
        (((400, 750), (900, 2001)), "inside the scene"),
        (((-1, 600),), "inside the scene"),
        (((101, 120),), "no visible frame"),
    ):
        set_caption_cues(brief, *((start, end, "Đưa tay tới.") for start, end in intervals))
        rejected = runner.invoke(main, ["tick", "lamp"])
        assert rejected.exit_code == 1, rejected.output
        assert error in rejected.output
        assert [path.read_bytes() for path in paths] == original
        assert json.loads(state.read_bytes())["stages"]["preview"]["artifacts"] == previous


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
def test_caption_boundary_and_text_only_edit_keep_scene_motion(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, 990)
    video = channel / "videos/lamp"
    brief = video / "brief.md"
    bundle = video / "artifacts/preview/clip"
    scene = bundle / "scene.json"

    def decode(*args: str) -> bytes:
        return subprocess.check_output(["ffmpeg", "-v", "error", "-i", "preview.mp4", *args, "-"], cwd=bundle)

    def frames(filter_graph: str, pixels: int) -> list[bytes]:
        decoded = decode(
            "-vf", filter_graph, "-pix_fmt", "gray", "-fps_mode", "passthrough", "-f", "rawvideo"
        )
        assert len(decoded) == 60 * pixels
        return [decoded[offset : offset + pixels] for offset in range(0, len(decoded), pixels)]

    def caption_images() -> list[bytes]:
        return frames("crop=440:100:50:728", 440 * 100)

    def caption_rows(captions: list[bytes]) -> list[tuple[bool, bool]]:
        middle = 440 * 50
        return [
            (
                sum(value > 160 for value in image[:middle]) > 120,
                sum(value > 160 for value in image[middle:]) > 120,
            )
            for image in captions
        ]

    def action() -> list[bytes]:
        return frames("crop=400:600:52:80,scale=100:150", 100 * 150)

    def difference(before: bytes, after: bytes) -> float:
        return sum(abs(a - b) for a, b in zip(before, after, strict=True)) / len(before)

    def assert_same_motion(before: list[bytes], after: list[bytes]) -> None:
        # A caption edit can change encoder rounding, but not the action pictured.
        assert max(difference(a, b) for a, b in zip(before, after, strict=True)) < 0.75

    def render(*cues: tuple[int, int, str]) -> None:
        set_caption_cues(brief, *cues)
        result = runner.invoke(main, ["tick", "lamp"])
        assert result.exit_code == 0, result.output
        report = json.loads((bundle.parent / "action-evidence/report.json").read_bytes())
        assert report["status"] == "clear", report
        assert report["scene_id"] == "scene-001"
        assert report["video_sha256"] == sha256((bundle / "preview.mp4").read_bytes()).hexdigest()

    first, second = "Ấn công tắc.", "Đèn sáng!"
    # Obtain each glyph reference from a one-cue render. Both texts are one line.
    render((117, 1751, first))
    first_reference = caption_images()[22:25]
    pilot_handoff = json.loads(scene.read_bytes())
    pilot_motion = action()
    audio = decode("-vn", "-f", "s16le")
    pcm = [sample for (sample,) in struct.iter_unpack("<h", audio)]
    assert len(pcm) >= 2 * 48000
    assert max(map(abs, pcm[:47040])) < 1024
    assert max(map(abs, pcm[58080:96000])) < 1024
    # The fixture contains a 500 Hz square pulse from 990 to 1190 ms.
    pulse = pcm[48000:51840]
    assert sum(sample if i % 96 < 48 else -sample for i, sample in enumerate(pulse)) / len(pulse) > 12000

    render((117, 1751, second))
    second_reference = caption_images()[22:25]

    def assert_caption_text(images: list[bytes], *, swapped: bool = False) -> None:
        for index, image in enumerate(images[22:25]):
            first_mask, second_mask = first_reference[index], second_reference[index]
            want, other = (first_mask, second_mask) if (index == 0) != swapped else (second_mask, first_mask)
            expected, unexpected = difference(image, want), difference(image, other)
            assert expected < unexpected / 4, f"Unexpected glyphs at frame {22 + index}"

    # Keep the base letters (including Đ), layout and cue boundary identical.
    render((117, 757, "An cong tac."), (757, 1751, "Đen sang!"))
    unaccented = caption_images()[22:25]

    # 757 ms is between frames 22 and 23, while the hand is still reaching.
    render((117, 757, first), (757, 1751, second))
    handoff = json.loads(scene.read_bytes())
    assert handoff["inputs"] == pilot_handoff["inputs"]
    assert {key: val for key, val in handoff["scene"].items() if key != "clip_sha256"} == {
        key: val for key, val in pilot_handoff["scene"].items() if key != "clip_sha256"
    }
    assert [(cue["on"], cue["off"], cue["text"]) for cue in handoff["caption_cues"]] == [
        (4, 23, first),
        (23, 53, second),
    ]
    pts = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp_time",
                "-of",
                "json",
                "preview.mp4",
            ],
            cwd=bundle,
        )
    )["frames"]
    assert [float(frame["best_effort_timestamp_time"]) for frame in pts] == pytest.approx(
        [index / 30 for index in range(60)], abs=1e-6
    )
    absent, one_line = (False, False), (False, True)
    captions = caption_images()
    assert caption_rows(captions) == [absent] * 4 + [one_line] * 49 + [absent] * 7
    assert_caption_text(captions)
    for frame, plain in enumerate(unaccented, start=22):
        # Count bright strokes absent from the plain text, not small codec differences.
        added = sum(a > 180 and b < 80 for a, b in zip(captions[frame], plain, strict=True))
        assert added > 40, f"Missing Vietnamese diacritics at frame {frame}"
    motion = action()
    assert_same_motion(pilot_motion, motion)
    assert difference(motion[22], motion[23]) > 0.3
    assert difference(motion[23], motion[24]) > 0.3
    assert decode("-vn", "-f", "s16le") == audio

    render((117, 757, second), (757, 1751, first))
    assert_caption_text(caption_images(), swapped=True)
    assert_same_motion(motion, action())
    assert decode("-vn", "-f", "s16le") == audio
