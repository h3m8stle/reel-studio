import json
import math
import os
import shutil
import struct
import subprocess
import wave
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_stickman_b3 import stub_b3_drawing as stub_b3_drawing

from reel.agents import AGENT_ADAPTERS
from reel.cli import main

RATE = 16000
JOINT_MS = 10017
FREE_BOX = b"\0\0\0\x08free"


class B3Reviewer:
    reads_images = True
    judged_sha256: str | None = None
    script_finding: str | None = None

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        context = json.JSONDecoder().raw_decode(prompt.split("Stage context (JSON):\n", 1)[1])[0]
        assessments = []
        match context["stage"]:
            case "review-script":
                assert not images
            case "judge":
                evidence = Path(context["inputs"]["evidence"])
                index = json.loads((evidence / "index.json").read_bytes())
                assert images
                assert all(image.parent == evidence for image in images)
                assert not list(evidence.glob("*.mp4"))
                assert not (evidence / "action-evidence").exists()
                self.judged_sha256 = index["final_sha256"]
                for check in index["visual_checks"]:
                    times = [
                        frame["time_ms"]
                        for frame in index["frames"]
                        if check["start_ms"] <= frame["time_ms"] < check["end_ms"]
                    ]
                    if times:
                        assessments.append(
                            {
                                "id": check["id"],
                                "result": "supported",
                                "frames_ms": times[:1],
                                "seen": "Synthetic reviewer fixture: expected lamp state.",
                            }
                        )
            case stage:
                pytest.fail(f"Unexpected Codex stage: {stage}")
        review = {"defects": [], "visual_meaning": assessments}
        if context["stage"] == "review-script" and self.script_finding:
            review["cannot_judge"] = [{"item": "script-meaning", "reason": self.script_finding}]
        (work / "review.json").write_text(json.dumps(review), encoding="utf-8")
        return 0


def invoke(*args: str, exit_code: int = 0) -> str:
    result = CliRunner().invoke(main, args)
    assert result.exit_code == exit_code, (result.output, result.exception)
    return result.output


def setup_short(channel, tmp_path, monkeypatch, *, three_scenes=False, rate=RATE):
    reviewer = B3Reviewer()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", reviewer)
    monkeypatch.setenv("REEL_RECORDINGS", str(tmp_path))
    close_start_ms = 14500 if three_scenes else JOINT_MS
    end_ms = 19000 if three_scenes else 13000
    take = tmp_path / "take.wav"
    # One uninterrupted calibration sweep; no speech, music, or external media.
    seconds = (sample / rate for sample in range(end_ms * rate // 1000))
    pcm = tuple(round(12000 * math.sin(math.tau * (173 * t + 12 * t * t))) for t in seconds)
    with wave.open(str(take), "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", ""))
        audio.writeframes(struct.pack(f"<{len(pcm)}h", *pcm))
    digest = sha256(take.read_bytes()).hexdigest()
    take.rename(tmp_path / f"{digest}.wav")
    scenes = [{"id": "open", "end_ms": JOINT_MS, "press_ms": 5000, "action": "on"}]
    cues = [(0, 4757, "Chạm công tắc."), (4757, JOINT_MS, "Đèn sáng.\nChờ một chút.")]
    if three_scenes:
        scenes.append({"id": "middle", "end_ms": close_start_ms, "press_ms": 12500, "action": "on"})
        cues.append((JOINT_MS, close_start_ms, "Lại bật đèn."))
    scenes.append({"id": "close", "end_ms": end_ms, "press_ms": end_ms - 1463, "action": "off"})
    cues.append((close_start_ms, end_ms, "Tắt đèn."))
    brief = tmp_path / "brief.md"
    brief.write_text(
        json.dumps(
            {
                "recording_sha256": digest,
                "difficult_scene": "close",
                "scenes": scenes,
                "caption_cues": [{"start_ms": a, "end_ms": b, "text": text} for a, b, text in cues],
            }
        ),
        encoding="utf-8",
    )
    invoke("pack", "add", "stickman-b3")
    invoke("new", "lamp", "--pipeline", "stickman-b3.short", "--brief", str(brief))
    invoke("check")
    return channel / "videos/lamp", reviewer, pcm


def field(shown: str, label: str = "Revision") -> str:
    prefix = f"{label}: "
    return next(line.removeprefix(prefix) for line in shown.splitlines() if line.startswith(prefix))


def tick_to(gate: str) -> str:
    assert f"Waiting for gate {gate!r}" in invoke("tick", "lamp")
    return invoke("gate", "show", "lamp", gate)


def record_fixture_playback(shown: str, *, exit_code: int = 0) -> str:
    return invoke(
        "gate",
        "playback",
        "lamp",
        field(shown, "Playback revision"),
        "short",
        "pass",
        "--reason",
        "Synthetic fixture receipt; not an owner playback decision.",
        exit_code=exit_code,
    )


def test_short_reuses_style_for_reformatted_brief_and_final_for_draw_only_changes(
    channel, tmp_path, monkeypatch, stub_b3_drawing
):
    video, _, _ = setup_short(channel, tmp_path, monkeypatch)
    for gate in ("g2", "style"):
        invoke("approve", "lamp", gate, field(tick_to(gate)))
    first = tick_to("g3")
    hook = video / "artifacts/style/hook.mp4"
    final = video / "artifacts/final/final.mp4"
    original_hook = hook.stat().st_mtime_ns
    original_final = final.stat().st_mtime_ns
    # The pilot diagnostic is not part of Short style or the G3 evidence.
    detector = channel / "packs/stickman-b3/action_review.py"
    detector.write_text(detector.read_text(encoding="utf-8") + "\n# Pilot-only edit.\n", encoding="utf-8")
    assert field(tick_to("g3")) == field(first)
    assert final.stat().st_mtime_ns == original_final
    brief = video / "brief.md"
    brief.write_text(json.dumps(json.loads(brief.read_bytes()), indent=4), encoding="utf-8")
    assert "script: stale" in invoke("status", "lamp")
    assert field(tick_to("g3")) == field(first)
    assert hook.stat().st_mtime_ns == original_hook

    # The drawing stub produces identical pixels for a different font. Style must
    # run again, but joining the same encoded pictures needs no new assembly.
    (tmp_path / "Stub.ttf").write_bytes(b"new fixture font")
    assert "style: stale" in invoke("status", "lamp")
    assert field(tick_to("g3")) == field(first)
    assert hook.stat().st_mtime_ns != original_hook
    assert final.stat().st_mtime_ns == original_final

    # Conversely a tool version change matters even with identical input bytes.
    probe = stub_b3_drawing / "ffprobe"
    probe.write_text(
        '#!/bin/sh\nif [ "$1" = "-version" ]; then echo "ffprobe version fixture"; exit 0; fi\n'
        'exec "$REAL_PROBE" "$@"\n'
    )
    monkeypatch.setenv("REAL_PROBE", str(shutil.which("ffprobe")))
    probe.chmod(0o755)
    invoke("approve", "lamp", "style", field(tick_to("style")))
    tick_to("g3")
    assert final.stat().st_mtime_ns != original_final


@pytest.mark.usefixtures("stub_b3_drawing")
def test_owner_supplied_script_finding_stops_without_a_rewrite(channel, tmp_path, monkeypatch):
    video, reviewer, _ = setup_short(channel, tmp_path, monkeypatch)
    reviewer.script_finding = "The transcript needs a corrected recording."
    shown = tick_to("g2")
    assert reviewer.script_finding in shown
    assert "Review rounds: 0/4" in shown
    invoke("approve", "lamp", "g2", field(shown), exit_code=1)
    assert not (video / "artifacts/style").exists()


@pytest.mark.usefixtures("stub_b3_drawing")
def test_b3_short_gates_rerun_and_handoff_bind_exact_media(channel, tmp_path, monkeypatch):
    video, reviewer, _ = setup_short(channel, tmp_path, monkeypatch, three_scenes=True)
    artifacts = video / "artifacts"
    script = artifacts / "script/script.json"
    shown = tick_to("g2")
    assert "Cross-review: clear" in shown
    g2 = field(shown)
    assert json.loads(script.read_bytes()) == json.loads((video / "brief.md").read_bytes())
    assert not (artifacts / "style/hook.mp4").exists()
    invoke("approve", "lamp", "g2", g2)
    old_style = field(tick_to("style"))
    hook = artifacts / "style/hook.mp4"
    assert hook.is_file()
    assert (artifacts / "style/difficult.mp4").is_file()
    assert not (artifacts / "render").exists()

    # Timing changes must reopen G2 and get a fresh style revision.
    brief = video / "brief.md"
    revised = json.loads(brief.read_bytes())
    revised["scenes"][0]["press_ms"] = 4900
    brief.write_text(json.dumps(revised), encoding="utf-8")
    assert "script: stale" in invoke("status", "lamp")
    new_g2 = field(tick_to("g2"))
    assert new_g2 != g2
    invoke("approve", "lamp", "g2", g2, exit_code=1)
    assert json.loads(script.read_bytes())["scenes"][0]["press_ms"] == 4900
    invoke("approve", "lamp", "g2", new_g2)
    style = field(tick_to("style"))
    assert style != old_style
    invoke("approve", "lamp", "style", style)
    original_hook = hook.read_bytes()
    hook.write_bytes(original_hook + FREE_BOX)
    assert field(tick_to("style")) != style
    invoke("approve", "lamp", "style", style, exit_code=1)
    assert not (artifacts / "render").exists()
    hook.write_bytes(original_hook)

    final = artifacts / "final/final.mp4"
    first = tick_to("g3")
    digest = sha256(final.read_bytes()).hexdigest()
    assert field(first, "Playback SHA-256") == reviewer.judged_sha256 == digest
    assert "short: not recorded — 00:00.000–00:10.000" in first
    middle = artifacts / "render/items/middle/clip.mp4"
    assert middle.is_file()
    assert "Visual meaning — supported" in first
    assert "Record continuous playback" in invoke("approve", "lamp", "g3", field(first), exit_code=1)
    invoke("handoff", "lamp", exit_code=1)
    record_fixture_playback(first)
    assert "requires a current approved G3 revision" in invoke("handoff", "lamp", exit_code=1)

    note = "Rerun the synthetic cut for review."
    invoke("reject", "lamp", "g3", field(first), "--note", note)
    rerun = tick_to("g3")
    assert f"Last rejection: {note}" in rerun
    assert field(rerun) != field(first)
    assert "short: not recorded" in rerun
    assert "does not match the requested revision" in record_fixture_playback(first, exit_code=1)
    record_fixture_playback(rerun)
    invoke("approve", "lamp", "g3", field(rerun))

    # Even a valid trailing MP4 box changes the media the receipt and review can cover.
    approved = final.read_bytes()
    approved_digest = sha256(approved).hexdigest()
    assert field(rerun, "Playback SHA-256") == reviewer.judged_sha256 == approved_digest
    final.write_bytes(approved + FREE_BOX)
    assert "g3 (final): approved" not in invoke("gate", "show", "lamp", "g3")
    invoke("handoff", "lamp", exit_code=1)
    final.write_bytes(approved)
    assert f"SHA-256 {approved_digest}" in invoke("handoff", "lamp")

    # A new hook must not cause the independent middle clip to be rendered again.
    previous = middle.stat()
    revised["scenes"][0]["press_ms"] = 5100
    brief.write_text(json.dumps(revised), encoding="utf-8")
    for gate in ("g2", "style"):
        invoke("approve", "lamp", gate, field(tick_to(gate)))
    tick_to("g3")
    assert middle.stat().st_mtime_ns == previous.st_mtime_ns


@pytest.mark.parametrize(
    ("problem", "diagnostic"),
    [("hook", "opening hook"), ("cue", "crosses the end of scene")],
)
def test_b3_short_rejects_invalid_timing_before_g2(channel, tmp_path, monkeypatch, problem, diagnostic):
    video, _, _ = setup_short(channel, tmp_path, monkeypatch)
    brief = video / "brief.md"
    data = json.loads(brief.read_bytes())
    if problem == "hook":
        data["scenes"][0]["end_ms"] = 9500
        data["caption_cues"][1]["end_ms"] = data["caption_cues"][2]["start_ms"] = 9500
    else:
        data["caption_cues"][1]["end_ms"] = data["caption_cues"][2]["start_ms"] = 10117
    brief.write_text(json.dumps(data), encoding="utf-8")
    assert diagnostic in invoke("tick", "lamp", exit_code=1).lower()
    assert not (video / "artifacts/script/script.json").exists()


def decode(media: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", media.name, *args, "-"], cwd=media.parent, shell=False
    )


@pytest.mark.skipif(os.environ.get("REEL_TEST_B3") != "1", reason="Needs the optional local B3 runtime")
@pytest.mark.parametrize(("rate", "three_scenes"), [(8000, True), (16000, False)])
def test_b3_short_decoded_captions_scene_joint_and_continuous_audio(
    channel, tmp_path, monkeypatch, rate, three_scenes
):
    video, reviewer, source_pcm = setup_short(
        channel, tmp_path, monkeypatch, rate=rate, three_scenes=three_scenes
    )
    for gate in ("g2", "style"):
        invoke("approve", "lamp", gate, field(tick_to(gate)))
    g3 = tick_to("g3")
    if not three_scenes:
        # No two-second sample falls between the joint and the final press.
        assert "Visual meaning — insufficient evidence" in g3
        assert "waiting for the owner" in g3
        assert "Review rounds: 0/4" in g3
        record_fixture_playback(g3)
        revision = field(g3)
        assert "--accept-defects" in invoke("approve", "lamp", "g3", revision, exit_code=1)
        invoke(
            "approve",
            "lamp",
            "g3",
            revision,
            "--accept-defects",
            "--reason",
            "Fixture only: accept the missing pre-contact sample.",
        )
        approved = invoke("gate", "show", "lamp", "g3")
        assert "g3 (final): approved" in approved
        assert field(approved, "Playback G3 revision") == revision
        assert field(approved, "Playback revision") == field(g3, "Playback revision")
    artifacts = video / "artifacts"
    final = artifacts / "final/final.mp4"
    evidence = json.loads((artifacts / "extract/evidence/index.json").read_bytes())
    assert evidence["final_sha256"] == reviewer.judged_sha256 == sha256(final.read_bytes()).hexdigest()
    assert field(g3, "Playback SHA-256") == evidence["final_sha256"]

    (picture,) = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_frames",
                "-show_entries",
                "stream=width,height,r_frame_rate,nb_read_frames",
                "-of",
                "json",
                final.name,
            ],
            cwd=final.parent,
            shell=False,
        )
    )["streams"]
    assert picture == {
        "width": 540,
        "height": 960,
        "r_frame_rate": "30/1",
        "nb_read_frames": "570" if three_scenes else "390",
    }
    captions = decode(
        final,
        "-an",
        "-vf",
        "select='between(n,141,144)+between(n,299,302)',crop=440:100:50:728",
        "-pix_fmt",
        "gray",
        "-fps_mode",
        "passthrough",
        "-threads",
        "1",
        "-f",
        "rawvideo",
    )
    frame_bytes, line_bytes = 44000, 22000
    assert len(captions) == 8 * frame_bytes
    rows = []
    for offset in range(0, len(captions), frame_bytes):
        first = captions[offset : offset + line_bytes]
        second = captions[offset + line_bytes : offset + frame_bytes]
        rows.append((sum(pixel > 160 for pixel in first) > 120, sum(pixel > 160 for pixel in second) > 120))
    # At 4757 ms the second cue starts on frame 143. At 10017 ms the next scene
    # starts on frame 301, not frame 300 or 302. One vs. two lines distinguish the cues.
    assert rows == [(False, True)] * 2 + [(True, True)] * 4 + [(False, True)] * 2
    lamp = decode(
        final,
        "-an",
        "-vf",
        "crop=4:4:388:238",
        "-pix_fmt",
        "gray",
        "-threads",
        "1",
        "-f",
        "rawvideo",
    )
    assert lamp[149 * 16] < 140 < lamp[150 * 16]
    if three_scenes:
        assert lamp[300 * 16] > 140 > lamp[301 * 16]
        assert lamp[374 * 16] < 140 < lamp[375 * 16]
        assert lamp[526 * 16] > 140 > lamp[527 * 16]
        middle = artifacts / "render/items/middle/clip.mp4"
        assert "Lại bật đèn." in (artifacts / "prepare/scenes.json").read_text(encoding="utf-8")
        assert "Lại bật đèn." in (artifacts / "extract/evidence/narration.json").read_text(encoding="utf-8")
        for clip, start, stop in ((middle, 301, 435), (artifacts / "style/difficult.mp4", 435, 570)):
            frames = decode(clip, "-an", "-vf", "crop=4:4:388:238", "-pix_fmt", "gray", "-f", "rawvideo")
            assert lamp[start * 16 : stop * 16] == frames
    else:
        assert lamp[346 * 16] > 140 > lamp[347 * 16]

    raw_pcm = decode(final, "-vn", "-ac", "1", "-f", "s16le")
    pcm = tuple(sample for (sample,) in struct.iter_unpack("<h", raw_pcm))
    assert len(source_pcm) <= len(pcm) <= len(source_pcm) + 1024
    # Compare on the original recording clock, in 10 ms windows. A silent gap or
    # clock jump at the scene joint fails even when total audio duration is right.
    window = rate // 100
    for start in range(0, len(source_pcm), window):
        want = source_pcm[start : start + window]
        actual = pcm[start : start + window]
        error = sum((a - b) ** 2 for a, b in zip(actual, want, strict=True))
        assert error < 0.25 * sum(sample**2 for sample in want), f"Audio mismatch at {start / rate:.3f}s"
