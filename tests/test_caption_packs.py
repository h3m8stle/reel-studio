import json
import os
import subprocess
import sys
import wave
from hashlib import sha256
from pathlib import Path
from shutil import which

import pytest
from click.testing import CliRunner

from reel.cli import main

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CAPTIONS = EXAMPLES / "caption-presentation"


def _run(*argv):
    return subprocess.run(list(argv), shell=False, check=True, capture_output=True).stdout


def _make_voice(path, sample=517):
    with wave.open(str(path), "wb") as signal:
        signal.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        high, low = (value.to_bytes(2, "little", signed=True) * 20 for value in (sample, -sample))
        cycle = high + low
        signal.writeframes(cycle * 2452)


def _fake_media_tools(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, code in {
        "osascript": """\
import json
from pathlib import Path

request = json.loads(Path("cards.json").read_bytes())
for name, cue in request["cards"].items():
    stem = Path(name)
    payload = json.dumps(cue, ensure_ascii=False).encode() + b"\\n"
    stem.write_bytes(payload)
    stem.with_suffix(".svg").write_bytes(payload)
""",
        "sips": """\
from pathlib import Path
import sys

for name in sys.argv[1:]:
    if name.endswith(".svg"):
        frame = Path(name)
        frame.with_suffix(".png").write_bytes(frame.read_bytes())
""",
        "ffmpeg": """\
from pathlib import Path
import sys

args = sys.argv[1:]
if "pipe:0" in args:
    contents = sys.stdin.buffer.read()
else:
    contents = Path(args[args.index("-i") + 1]).read_bytes()
Path(args[-1]).write_bytes(contents)
""",
    }.items():
        tool = tools / name
        tool.write_text(f"#!{sys.executable}\n{code}")
        tool.chmod(0o755)
    return tools


def test_two_caption_packs_install_and_promote_on_a_portable_executor(tmp_path, monkeypatch):
    tools = _fake_media_tools(tmp_path)
    command_paths = (str(tools), str(Path(sys.executable).parent), os.environ["PATH"])
    monkeypatch.setenv("PATH", os.pathsep.join(command_paths))
    channel = tmp_path / "channel"
    runner = CliRunner()

    def reel(*args):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output

    reel("init", "--pack", "demo", str(channel))
    monkeypatch.chdir(channel)
    positioning = (EXAMPLES / "demo-positioning.yaml").read_bytes()
    Path("g1/positioning.yaml").write_bytes(positioning)
    reel("g1", "approve", sha256(positioning).hexdigest(), "--by", "Owner")
    voice = tmp_path / "voice.wav"
    _make_voice(voice)
    source = CAPTIONS / "sample.json"
    for pack, final_path, export_path in (
        ("caption-portrait", "final/short.mp4", "captions/short.srt"),
        ("caption-landscape", "release/feature.mp4", "dialogue/dialogue.srt"),
    ):
        _run(sys.executable, str(CAPTIONS / "install.py"), str(channel), pack, str(voice))
        reel("check")
        reel("new", pack, "--pipeline", f"{pack}.sample", "--brief", str(source))
        reel("tick", pack)
        artifacts = Path("videos", pack, "artifacts")
        movie = (artifacts / final_path).read_text()
        cues = [cue for frame in movie.splitlines() if (cue := json.loads(frame))]
        assert not any(cue["emphasis"] for cue in cues)
        visible = {tuple(cue["lines"]) for cue in cues}
        assert visible == {
            ("Bạn từng thấy giọt nước đổ", "ở mặt ngoài chưa?"),
            ("Ta đang nói về", "không khí quanh ly."),
        }
        assert "00:00:00,000 --> 00:00:03,140" in (artifacts / export_path).read_text()
        if pack == "caption-portrait":
            _reject_stale_or_invalid_inputs(tmp_path, Path("packs", pack), artifacts)
            preview = "preview/review/preview.mp4"
            revision = "preview/review/revision.json"
            kept_media = (preview, revision, final_path)
            kept_sources = ("voice/sample-voice.wav", export_path)
            sources = [(artifacts / path).read_bytes() for path in kept_sources]

            reel("new", "also-plain", "--pipeline", f"{pack}.sample", "--brief", str(source))
            reel("tick", "also-plain")
            other = Path("videos/also-plain")
            other_paths = [other / "artifacts" / path for path in (*kept_media, *kept_sources)]
            other_paths.append(other / "state.json")
            other_snapshot = [path.read_bytes() for path in other_paths]

            settings = artifacts.parent / "video.yaml"
            settings.write_text(f"pipeline: {pack}.sample\nparams: {{caption_style: emphasis}}\n")
            reel("tick", pack)
            rendered = (artifacts / final_path).read_text()
            assert any(cue["emphasis"] for line in rendered.splitlines() if (cue := json.loads(line)))
            assert (artifacts / preview).read_text() == rendered
            assert [(artifacts / path).read_bytes() for path in kept_sources] == sources
            status = runner.invoke(main, ["status", "also-plain"])
            assert status.exit_code == 0, status.output
            assert "preview: complete" in status.output
            assert "final: complete" in status.output
            assert [path.read_bytes() for path in other_paths] == other_snapshot

            promoted = [(artifacts / path).read_bytes() for path in kept_media]
            settings.write_text(f"pipeline: {pack}.sample\nparams: {{caption_style: unknown}}\n")
            failed = runner.invoke(main, ["tick", pack])
            assert failed.exit_code == 1, failed.output
            assert "Unknown caption style 'unknown'" in failed.output
            assert [(artifacts / path).read_bytes() for path in kept_media] == promoted

    reel("new", "legacy", "--pipeline", "demo.text", "--brief", str(CAPTIONS / "sample.json"))
    reel("tick", "legacy")
    legacy = Path("videos/legacy/artifacts/write/script.md").read_bytes()
    assert legacy == (CAPTIONS / "sample.json").read_bytes()


def _reject_stale_or_invalid_inputs(tmp_path, pack, artifacts):
    staging = tmp_path / "rejected"
    staging.mkdir()
    inputs = {
        "brief": str(CAPTIONS / "sample.json"),
        "speech": str((artifacts / "voice/sample-voice.wav").resolve()),
        "preview": str((artifacts / "preview/review").resolve()),
        "captions": str((artifacts / "captions/short.srt").resolve()),
    }

    def reject(expected, *command):
        result = subprocess.run(
            [sys.executable, "caption_video.py", *command],
            cwd=pack,
            env={**os.environ, "REEL_STAGING": str(staging), "REEL_INPUTS": json.dumps(inputs)},
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert expected in result.stderr
        assert not (staging / "stale.mp4").exists()

    settings = pack / "portrait.json"
    original = settings.read_bytes()
    layout = json.loads(original)
    layout["card"][0] += 2
    settings.write_text(json.dumps(layout))
    final_args = ("final", "portrait.json", "portrait.js", "speech", "preview", "captions")
    reject("Caption preview is stale", *final_args, "stale.mp4")
    layout["frame_rate"] = 0
    settings.write_text(json.dumps(layout))
    reject("frame_rate", *final_args, "stale.mp4")
    settings.write_bytes(original)

    replacement = tmp_path / "new-voice.wav"
    _make_voice(replacement, sample=725)
    inputs["speech"] = str(replacement)
    reject("Caption preview is stale", *final_args, "stale.mp4")
    for invalid in ("../escaped.mp4", "-bad.mp4", str(tmp_path / "escaped.mp4")):
        reject("Expected a safe relative", *final_args, invalid)
    assert not (tmp_path / "escaped.mp4").exists()

    short_brief = tmp_path / "too-short.json"
    short_brief.write_text('{"source":[{"text":"flash","start_ms":1,"end_ms":2}],"groups":[{"cue_count":1}]}')
    inputs["brief"] = str(short_brief)
    reject("has no frame", "preview", "portrait.json", "portrait.js", "speech", "zero-frame")
    with wave.open(str(replacement), "wb") as empty_recording:
        empty_recording.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
    reject("A nonempty recording", "preview", "portrait.json", "portrait.js", "speech", "empty")


def _size(movie):
    return _run(
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0",
        str(movie),
    ).strip()


def _movie_revision(movie):
    return (
        _run(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format_tags=comment",
            "-of",
            "default=nw=1:nk=1",
            str(movie),
        )
        .decode()
        .strip()
    )


def _frame(movie, seconds):
    return _run(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-ss",
        seconds,
        "-i",
        str(movie),
        "-frames:v",
        "1",
        "-vf",
        "scale=96:96",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "-",
    )


def _visible_changes(first, second):
    return sum(abs(a - b) >= 15 for a, b in zip(first, second, strict=True))


def _audio_hash(movie):
    return _run(
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(movie), "-map", "0:a", "-f", "hash", "-"
    ).strip()


@pytest.mark.skipif(
    sys.platform != "darwin" or not all(which(tool) for tool in ("ffmpeg", "ffprobe", "sips", "osascript")),
    reason="The real-media examples use macOS AppKit, SVG rasterization, and FFmpeg.",
)
def test_two_packs_render_real_preview_and_final_from_one_caption_source(tmp_path, monkeypatch):
    runner = CliRunner()

    def reel(*args):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output

    channel = tmp_path / "channel"
    reel("init", str(channel))
    monkeypatch.chdir(channel)
    monkeypatch.setenv("PATH", os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])))
    positioning = (EXAMPLES / "demo-positioning.yaml").read_bytes()
    Path("g1/positioning.yaml").write_bytes(positioning)
    reel("g1", "approve", sha256(positioning).hexdigest(), "--by", "Owner")
    source = CAPTIONS / "sample.json"
    voice = tmp_path / "voice.wav"
    _make_voice(voice)

    exports = []
    for pack, layout_path, preview_path, final_path, export_path, size in (
        (
            "caption-portrait",
            "portrait.json",
            "preview/review",
            "final/short.mp4",
            "captions/short.srt",
            b"360,640",
        ),
        (
            "caption-landscape",
            "wide.json",
            "screening/screen",
            "release/feature.mp4",
            "dialogue/dialogue.srt",
            b"640,360",
        ),
    ):
        copied = Path("packs", pack)
        _run(sys.executable, str(CAPTIONS / "install.py"), str(channel), pack, str(voice))
        reel("new", pack, "--pipeline", f"{pack}.sample", "--brief", str(source))
        reel("tick", pack)
        artifacts = Path("videos", pack, "artifacts")
        review = artifacts / preview_path
        preview = review / "preview.mp4"
        final = artifacts / final_path
        export = artifacts / export_path
        initial_revision = json.loads((review / "revision.json").read_bytes())["caption_revision"]
        assert initial_revision == _movie_revision(final)
        assert _size(preview) == _size(final) == size
        stable_frame = _frame(final, "11.4")
        stable_opening = [_frame(final, time) for time in ("1.8", "2.8")]
        assert _visible_changes(*stable_opening) == 0
        assert _visible_changes(stable_frame, stable_opening[0]) > 8
        assert _frame(preview, "11.4") == stable_frame
        original_audio = _audio_hash(final)
        assert _audio_hash(preview) == original_audio
        original_export = export.read_bytes()
        exports.append(original_export)

        if pack == "caption-portrait":
            reel("new", "emphasized", "--pipeline", f"{pack}.sample", "--brief", str(source))
            other = Path("videos/emphasized")
            override = f"pipeline: {pack}.sample\nparams: {{caption_style: emphasis}}\n"
            (other / "video.yaml").write_text(override)
            reel("tick", "emphasized")

            other_artifacts = other / "artifacts"
            other_preview = other_artifacts / preview_path / "preview.mp4"
            other_final = other_artifacts / final_path
            speech = Path("voice/sample-voice.wav")
            original_voice = sha256((artifacts / speech).read_bytes()).digest()
            other_files = [
                other_preview,
                other_final,
                other_artifacts / export_path,
                other_artifacts / speech,
            ]
            other_hashes = [sha256(path.read_bytes()).digest() for path in other_files]
            other_state = (other / "state.json").read_bytes()
            other_frame = _frame(other_final, "11.4")
            assert _frame(other_preview, "11.4") == other_frame
            assert _visible_changes(other_frame, stable_frame) > 8
            assert _audio_hash(other_preview) == _audio_hash(other_final) == original_audio
            assert (other_artifacts / export_path).read_bytes() == original_export
            assert other_hashes[-1] == original_voice

            (artifacts.parent / "video.yaml").write_text(override)
            pending = runner.invoke(main, ["status", pack])
            assert pending.exit_code == 0, pending.output
            for expected in ("voice: complete", "captions: complete", "preview: stale", "final: waiting"):
                assert expected in pending.output
        else:
            settings = copied / layout_path
            recipe = json.loads(settings.read_bytes())
            recipe["style"] = "emphasis"
            settings.write_text(json.dumps(recipe))
        reel("tick", pack)
        revised = json.loads((review / "revision.json").read_bytes())["caption_revision"]
        assert revised != initial_revision
        assert revised == _movie_revision(final)
        assert export.read_bytes() == original_export
        emphasized = _frame(final, "11.4")
        assert len(emphasized) == 96 * 96
        # A grayscale decode still sees the emphasis, and it is gone after the spoken interval.
        assert _visible_changes(emphasized, stable_frame) > 8
        assert _visible_changes(_frame(final, "12.0"), stable_frame) == 0
        assert _frame(preview, "11.4") == emphasized
        assert all(
            _visible_changes(_frame(final, time), opening) == 0
            for time, opening in zip(("1.8", "2.8"), stable_opening, strict=True)
        )
        assert _audio_hash(final) == original_audio

        if pack == "caption-portrait":
            assert emphasized == other_frame
            assert sha256((artifacts / speech).read_bytes()).digest() == original_voice
            assert [sha256(path.read_bytes()).digest() for path in other_files] == other_hashes
            assert (other / "state.json").read_bytes() == other_state
            other_status = runner.invoke(main, ["status", "emphasized"])
            assert other_status.exit_code == 0, other_status.output
            assert "preview: complete" in other_status.output
            assert "final: complete" in other_status.output

            brief = artifacts.parent / "brief.md"
            timing_update = json.loads(brief.read_bytes())
            timing_update["groups"][1]["targets"][0]["start_ms"] = 11500
            brief.write_text(json.dumps(timing_update, ensure_ascii=False), encoding="utf-8")
            reel("tick", pack)
            retimed = json.loads((review / "revision.json").read_bytes())["caption_revision"]
            assert retimed != revised
            assert retimed == _movie_revision(final)
            assert _visible_changes(_frame(final, "11.4"), stable_frame) == 0
            assert _visible_changes(_frame(final, "11.6"), stable_frame) > 8
            assert export.read_bytes() == original_export

    assert exports[0] == exports[1]
    exported = exports[0].decode()
    assert "00:00:00,000 --> 00:00:03,140\nBạn từng thấy giọt nước đổ\nở mặt ngoài chưa?" in exported
    assert "00:00:10,640 --> 00:00:12,260\nTa đang nói về\nkhông khí quanh ly." in exported
