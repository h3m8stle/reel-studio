import json
import os
import shutil
import struct
import subprocess
import zlib
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

import pytest
from click.testing import CliRunner
from test_stickman_b3 import setup_preview, style_revision

from reel.cli import main

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("node", "ffmpeg", "ffprobe")),
    reason="Needs Node and FFmpeg to encode the local preview fixture",
)

WIDTH, HEIGHT = 540, 960
INK, PAPER, GOLD, MINT, OFF, BLACK, WHITE = (
    (16, 37, 58),
    (255, 246, 220),
    (255, 204, 82),
    (108, 242, 192),
    (73, 100, 122),
    (0, 0, 0),
    (255, 255, 255),
)
type RGB = tuple[int, int, int]
type Box = tuple[int, int, int, int]


class Finding(TypedDict):
    code: str
    phase: str | None
    frame: int | None
    time_ms: int | None
    subject: str | None
    reason: str
    image: str | None


class Report(TypedDict):
    scene_id: str
    video_sha256: str
    status: str
    findings: list[Finding]


def _png(rectangles: list[tuple[Box, RGB]]) -> str:
    stride = WIDTH * 3 + 1  # Each PNG row begins with filter type 0.
    picture = bytearray((b"\0" + bytes(INK) * WIDTH) * HEIGHT)
    for (x, y, w, h), rgb in rectangles:
        row = bytes(rgb) * (min(x + w, WIDTH) - x)
        for line in range(y, y + h):
            offset = line * stride + 1 + x * 3
            picture[offset : offset + len(row)] = row

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return b64encode(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(picture, level=1))
        + chunk(b"IEND", b"")
    ).decode("ascii")


def _write_renderer(channel: Path, scenario: str) -> None:
    checkpoints = []
    poses = []
    pictures = []
    plan_offset = 1 if scenario == "shifted_clock" else 0
    resting_hand = (196, 506, 24, 24)
    contact_hand = (324, 432, 24, 24)
    for frame in range(16, 45):
        phase = "start" if frame < 30 else "contact" if frame < 44 else "end"
        progress = (frame - 16) / 14 if frame < 30 else min(1, (44 - frame) / 10)
        reach = progress**2 * (3 - 2 * progress)
        hand = (196 + round(128 * reach), 506 - round(74 * reach), 24, 24)
        # Only the switch's extent crosses the edge; its center sample stays visible.
        switch_x = 534 if scenario in ("clipped_switch", "unseen_edge") and phase == "end" else 366
        switch = (switch_x - 10, 434, 20, 24)
        lamp = (376, 226, 28, 28)
        lamp_rgb, switch_rgb = (OFF, GOLD) if phase == "start" else (GOLD, MINT)
        subjects = {
            "hand": {"box": (hand[0] + 8, hand[1] + 8, 8, 8), "bounds": hand, "rgb": PAPER},
            "switch": {"box": (switch_x - 4, 442, 8, 8), "bounds": switch, "rgb": switch_rgb},
            "lamp": {"box": (386, 236, 8, 8), "bounds": lamp, "rgb": lamp_rgb},
        }
        if frame in (16, 30, 44):
            checkpoints.append({"phase": phase, "frame": frame + plan_offset, "subjects": subjects})
        poses.append(subjects["hand"])
        rectangles = [(lamp, lamp_rgb), ((48, 662, 444, 4), OFF)]
        if scenario == "edge_line" and phase == "end":
            rectangles.append(((536, 550, 4, 24), MINT))
        elif not (scenario == "unseen_edge" and phase == "end"):
            rectangles.append((switch, switch_rgb))
        if scenario in ("frozen_hand", "static_both_hands") and phase == "contact":
            # The text and TV noise change without any motion at either hand location.
            rectangles += [((40, 790, 460, 100), BLACK), ((85, 835, 150, 12), WHITE)]
            rectangles += [
                ((40 + column * 20, 90, 20, 100), color)
                for column, color in enumerate((WHITE, MINT, OFF, GOLD) * 5)
            ]
        if scenario == "static_both_hands" and phase != "end":
            rectangles += [(resting_hand, PAPER), (contact_hand, PAPER)]
        elif scenario in ("both_snapped", "covered_snap"):
            rectangles.append((contact_hand if phase == "contact" else resting_hand, PAPER))
        elif scenario == "frozen_hand":
            rectangles.append((resting_hand, PAPER))
        elif (scenario, frame) not in (("missing_hand", 16), ("mixed_hold", 31)):
            rectangles.append((hand, PAPER))
        if (scenario in ("covered_hand", "covered_snap") and frame == 30) or (
            scenario == "mixed_hold" and frame == 32
        ):
            rectangles += [((90, 412, 264, 64), BLACK)]
            # Opaque caption covering the hand but not the switch.
            rectangles += [((x, 433, 4, 24), WHITE) for x in range(107, 349, 12)]
        if frame in (16, 30, 44):
            rectangles.append(((32, 32, 24, 24), WHITE))
        pictures.append(_png(rectangles))

    plan = {
        "scene_id": "scene-001",
        "ground": {"line": [48, 492, 664], "rgb": OFF},
        "checkpoints": checkpoints,
        "hold_end": 34,
        "poses": poses,
    }
    (channel / "packs/stickman-b3/draw.mjs").write_text(
        """import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
const [, , , directory, count, contact] = process.argv;
if (count !== '60' || contact !== '30') {
    throw new Error('Expected a two-second clip with contact at frame 30');
}
"""
        f"const plan = {json.dumps(plan)};\n"
        f"const pictures = {json.dumps(pictures)};\n"
        """const frames = pictures.map(png => Buffer.from(png, 'base64'));
for (let t = 0; t < Number(count); ++t) {
    const index = Math.max(0, Math.min(t - 16, frames.length - 1));
    writeFileSync(join(directory, String(t).padStart(3, '0') + '.png'), frames[index]);
}
writeFileSync(join(directory, 'action-plan.json'), JSON.stringify(plan));
console.log(JSON.stringify({node: process.versions.node, platform: process.platform, arch: process.arch}));
""",
        encoding="utf-8",
    )


@pytest.fixture
def action_preview(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CliRunner, Path, Path]:
    # On a 30 fps timeline 990 ms falls between frames 29 and 30.
    modules = tmp_path / "node_modules"
    canvas = modules / "@napi-rs/canvas"
    canvas.mkdir(parents=True)
    (canvas / "package.json").write_text('{"name":"@napi-rs/canvas","version":"0.1.100"}')
    monkeypatch.setenv("NODE_PATH", str(modules))
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    return runner, channel, channel / "videos/lamp/artifacts/preview"


def _tick_report(runner: CliRunner, preview: Path) -> Report:
    result = runner.invoke(main, ["tick", "lamp"])
    assert result.exit_code == 0, result.output
    status = runner.invoke(main, ["status", "lamp"])
    assert status.exit_code == 0, status.output
    assert "style (preview): waiting" in status.output
    report: Report = json.loads((preview / "action-evidence/report.json").read_text(encoding="utf-8"))
    assert report["scene_id"] == "scene-001"
    clip = preview / "clip/preview.mp4"
    scene = json.loads(clip.with_name("scene.json").read_bytes())["scene"]
    assert report["scene_id"] == scene["id"]
    assert report["video_sha256"] == scene["clip_sha256"] == sha256(clip.read_bytes()).hexdigest()
    return report


def _evidence(preview: Path, finding: Finding) -> Path:
    assert finding["reason"].strip()
    name = finding["image"]
    assert name is not None
    assert Path(name).name == name
    image = preview / "action-evidence" / name
    assert image.suffix == ".png"
    assert image.is_file()
    return image


def _decode_picture(source: Path, *options: str) -> bytes:
    return subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-threads",
            "1",
            "-i",
            str(source),
            *options,
            "-frames:v",
            "1",
            "-threads:v",
            "1",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        shell=False,
    )


def test_retrying_decode_preserves_style_for_the_same_clip(
    action_preview: tuple[CliRunner, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, "clear")
    monkeypatch.setenv("REAL_FFMPEG", str(shutil.which("ffmpeg")))
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text('#!/bin/sh\ncase " $* " in *" rawvideo "*) exit 1;; esac\nexec "$REAL_FFMPEG" "$@"\n')
    ffmpeg.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    first = _tick_report(runner, preview)
    assert first["status"] == "insufficient_evidence"
    revision = style_revision(runner)
    approved = runner.invoke(main, ["approve", "lamp", "style", revision])
    assert approved.exit_code == 0, approved.output

    ffmpeg.unlink()
    shutil.rmtree(preview / "action-evidence")
    resumed = runner.invoke(main, ["tick", "lamp"])
    assert resumed.exit_code == 0, resumed.output
    assert "is complete" in resumed.output
    assert style_revision(runner) == revision
    report = json.loads((preview / "action-evidence/report.json").read_bytes())
    assert report["status"] == "clear"
    assert report["video_sha256"] == first["video_sha256"]


def test_clear_action_can_hold_the_lamp_on(
    action_preview: tuple[CliRunner, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, "clear")
    # Only the blocking clip check may depend on ffprobe.
    probe = tmp_path / "ffprobe"
    monkeypatch.setenv("REAL_FFPROBE", str(shutil.which("ffprobe")))
    probe.write_text(
        '#!/bin/sh\ncase " $* " in *" -count_frames "*) exec "$REAL_FFPROBE" "$@";; *) exit 1;; esac\n'
    )
    probe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    report = _tick_report(runner, preview)

    assert report["status"] == "clear"
    assert report["findings"] == []
    probe.unlink()
    assert _tick_report(runner, preview) == report


@pytest.mark.parametrize(
    ("scenario", "review_status", "code", "subject", "phase", "frame", "time_ms"),
    [
        ("frozen_hand", "warning", "frozen", "hand", "contact", 30, 1000),
        ("clipped_switch", "warning", "out_of_frame", "switch", "end", 44, 1466),
        ("missing_hand", "insufficient_evidence", "insufficient_evidence", "hand", "start", 16, 533),
        ("unseen_edge", "insufficient_evidence", "insufficient_evidence", "switch", "end", 44, 1466),
        ("edge_line", "insufficient_evidence", "insufficient_evidence", "switch", "end", 44, 1466),
    ],
)
def test_action_review_points_to_the_affected_subject_and_time(
    action_preview: tuple[CliRunner, Path, Path],
    scenario: str,
    review_status: str,
    code: str,
    subject: str,
    phase: str,
    frame: int,
    time_ms: int,
) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, scenario)

    report = _tick_report(runner, preview)

    assert report["status"] == review_status
    assert [(f["code"], f["subject"], f["phase"], f["frame"], f["time_ms"]) for f in report["findings"]] == [
        (code, subject, phase, frame, time_ms)
    ]
    image = _evidence(preview, report["findings"][0])
    assert _decode_picture(image) == _decode_picture(
        preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{frame})"
    )


def test_matching_poses_do_not_hide_two_stalls(action_preview: tuple[CliRunner, Path, Path]) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, "both_snapped")

    report = _tick_report(runner, preview)

    assert report["status"] == "warning"
    assert [(f["code"], f["phase"], f["frame"]) for f in report["findings"]] == [
        ("frozen", "contact", 19),
        ("frozen", "end", 36),
    ]


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("mixed_hold", [("insufficient_evidence", 31), ("occluded", 32)]),
        ("covered_snap", [("occluded", 30), ("frozen", 19), ("frozen", 36)]),
    ],
)
def test_contact_evidence_does_not_mask_other_defects(
    action_preview: tuple[CliRunner, Path, Path], scenario: str, expected: list[tuple[str, int]]
) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, scenario)

    report = _tick_report(runner, preview)

    assert report["status"] == "warning"
    assert [(f["code"], f["frame"]) for f in report["findings"]] == expected
    for finding in report["findings"]:
        assert _decode_picture(_evidence(preview, finding)) == _decode_picture(
            preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{finding['frame']})"
        )


def test_unchanged_hand_probes_do_not_prove_movement(action_preview: tuple[CliRunner, Path, Path]) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, "static_both_hands")

    report = _tick_report(runner, preview)

    assert report["status"] == "insufficient_evidence"
    locations = [(f["code"], f["subject"], f["phase"], f["frame"], f["time_ms"]) for f in report["findings"]]
    assert ("insufficient_evidence", "hand", "contact", 30, 1000) in locations


def test_shifted_plan_has_no_verified_checkpoint_image(action_preview: tuple[CliRunner, Path, Path]) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, "shifted_clock")

    report = _tick_report(runner, preview)

    assert report["status"] == "insufficient_evidence"
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["code"] == "insufficient_evidence"
    assert finding["reason"].strip()
    assert (finding["subject"], finding["phase"], finding["frame"], finding["time_ms"]) == (None,) * 4
    assert finding["image"] is None
    assert not list((preview / "action-evidence").glob("*.png"))


def test_caption_evidence_matches_the_encoded_contact_and_is_replaced_on_rebuild(
    action_preview: tuple[CliRunner, Path, Path],
) -> None:
    runner, channel, preview = action_preview
    _write_renderer(channel, "covered_hand")

    report = _tick_report(runner, preview)

    assert report["status"] == "warning"
    assert [(f["code"], f["subject"], f["phase"], f["frame"], f["time_ms"]) for f in report["findings"]] == [
        ("occluded", "hand", "contact", 30, 1000)
    ]
    image = _evidence(preview, report["findings"][0])
    contact = _decode_picture(preview / "clip/preview.mp4", "-vf", r"select=eq(n\,30)")
    assert len(contact) == WIDTH * HEIGHT * 3
    assert _decode_picture(image) == contact

    _write_renderer(channel, "clear")
    rebuilt = _tick_report(runner, preview)

    assert rebuilt["video_sha256"] != report["video_sha256"]
    assert rebuilt["status"] == "clear"
    assert rebuilt["findings"] == []
    assert not image.exists()


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
def test_recovered_reach_stall_does_not_hide_missing_release_hand(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    preview = channel / "videos/lamp/artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    # Recover at contact and hold normally. Remove the arm and hand only on release frame 35.
    drawing = renderer.read_text().replace("keyState(hand, t)", "keyState(hand, t < press ? approach : t)")
    renderer.write_text(
        drawing.replace("  line(paper, 15,", "  if (t !== press + 5) {\n  line(paper, 15,").replace(
            "  circle(x,y,handRadius,paper);", "  circle(x,y,handRadius,paper);\n  }"
        )
    )

    report = _tick_report(runner, preview)
    assert report["status"] == "warning"
    assert [(f["code"], f["subject"], f["phase"], f["frame"], f["time_ms"]) for f in report["findings"]] == [
        ("frozen", "hand", "contact", 19, 633),
        ("insufficient_evidence", "hand", "end", 35, 1166),
    ]
    for finding in report["findings"]:
        assert _decode_picture(_evidence(preview, finding)) == _decode_picture(
            preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{finding['frame']})"
        )


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
@pytest.mark.parametrize(
    ("first_missing", "time_ms", "missing_switch"),
    [(31, 1033, False), (32, 1066, False), (32, 1066, True)],
)
def test_frozen_contact_does_not_explain_later_missing_hand(
    channel: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_missing: int,
    time_ms: int,
    missing_switch: bool,
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    preview = channel / "videos/lamp/artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    drawing = renderer.read_text()
    if missing_switch:
        # The switch disappears at contact, and the hand recovers before its separate gap.
        drawing = drawing.replace("  shape(button.x,button.y,", "  if (t !== press) shape(button.x,button.y,")
        pose = "t <= press ? approach : t"
    else:
        # Stay at the starting pose until the hand disappears, then recover at the last hold frame.
        pose = "t < 34 ? approach : t"
    drawing = drawing.replace("keyState(hand, t)", f"keyState(hand, {pose})")
    drawing = drawing.replace(
        "  line(paper, 15,", f"  if (t < {first_missing} || t >= 34) {{\n  line(paper, 15,"
    )
    renderer.write_text(
        drawing.replace("  circle(x,y,handRadius,paper);", "  circle(x,y,handRadius,paper);\n  }")
    )

    report = _tick_report(runner, preview)
    assert report["status"] == "warning"
    expected = [(30, 1000, "hand", "frozen"), (first_missing, time_ms, "hand", "insufficient_evidence")]
    if missing_switch:
        expected.append((30, 1000, "switch", "insufficient_evidence"))
    assert sorted((f["frame"], f["time_ms"], f["subject"], f["code"]) for f in report["findings"]) == sorted(
        expected
    )
    for finding in report["findings"]:
        assert _decode_picture(_evidence(preview, finding)) == _decode_picture(
            preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{finding['frame']})"
        )


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
def test_caption_then_missing_hand_across_release(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    preview = channel / "videos/lamp/artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    # Caption at 31, then no arm or hand from 32 through the first release frame at 35.
    drawing = renderer.read_text().replace(
        "  line(paper, 15,", "  if (t < 32 || t > 35) {\n  line(paper, 15,"
    )
    renderer.write_text(
        drawing.replace(
            "  circle(x,y,handRadius,paper);",
            """  circle(x,y,handRadius,paper);
  }
  if (t === 31) {
    ctx.fillStyle = '#000';
    ctx.fillRect(90, 412, 260, 64);
    ctx.fillStyle = '#fff';
    ctx.font = 'bold 26px sans-serif';
    ctx.fillText('Turn the lamp on', 109, 452);
  }""",
        )
    )

    report = _tick_report(runner, preview)
    assert report["status"] == "warning"
    assert [(f["code"], f["subject"], f["frame"], f["time_ms"]) for f in report["findings"]] == [
        ("occluded", "hand", 31, 1033),
        ("insufficient_evidence", "hand", 32, 1066),
    ]
    for finding in report["findings"]:
        assert _decode_picture(_evidence(preview, finding)) == _decode_picture(
            preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{finding['frame']})"
        )


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ([35, 39], [(35, 1166), (39, 1300)]),
        ([35, 36, 38, 39, 44], [(35, 1166), (38, 1266), (44, 1466)]),
        ([35, 39, 40, 41, 42, 43, 44], [(35, 1166), (44, 1466)]),
        ([29, 30, 31, 32, 33, 34, 35, 39], [(30, 1000), (39, 1300)]),
    ],
)
def test_distinct_hand_gaps_keep_separate_decoded_evidence(
    channel: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: list[int],
    expected: list[tuple[int, int]],
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    preview = channel / "videos/lamp/artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    drawing = renderer.read_text().replace(
        "  line(paper, 15,", f"  if (!{json.dumps(missing)}.includes(t)) {{\n  line(paper, 15,"
    )
    renderer.write_text(
        drawing.replace("  circle(x,y,handRadius,paper);", "  circle(x,y,handRadius,paper);\n  }")
    )

    report = _tick_report(runner, preview)
    assert report["status"] == "insufficient_evidence"
    assert sorted((f["code"], f["subject"], f["frame"], f["time_ms"]) for f in report["findings"]) == [
        ("insufficient_evidence", "hand", frame, time_ms) for frame, time_ms in expected
    ]
    for finding in report["findings"]:
        assert _decode_picture(_evidence(preview, finding)) == _decode_picture(
            preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{finding['frame']})"
        )


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
def test_renderer_can_extend_contact_without_moving_checkpoints(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    preview = channel / "videos/lamp/artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    original = renderer.read_text()
    extended = original.replace("press + 4", "press + 8")
    assert extended != original
    renderer.write_text(extended)
    report = _tick_report(runner, preview)
    assert report["status"] == "clear"
    assert report["findings"] == []

    renderer.write_text(extended.replace("keyState(hand, t)", "keyState(hand, Math.min(t, press))"))
    missing = _tick_report(runner, preview)
    assert missing["status"] == "warning"
    assert [(f["code"], f["phase"], f["frame"]) for f in missing["findings"]] == [("frozen", "end", 44)]


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
@pytest.mark.parametrize(
    ("motion", "caption_start"),
    [
        ("normal", 18),
        ("stall", 18),
        ("single_reveal", 16),
        ("stall", 16),
        ("single_reveal", 17),
        ("reveal_pair", 17),
        ("stall_through_contact", 17),
        ("contact_only_reveal", 17),
    ],
)
def test_caption_during_reach_does_not_decide_later_motion(
    channel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, motion: str, caption_start: int
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    preview = channel / "videos/lamp/artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    drawing = renderer.read_text()
    pose = {
        "stall": "t < press ? approach : t",
        "single_reveal": "t === 19 ? approach : t",
        "reveal_pair": "t >= 19 && t <= 20 ? approach : t",
        "stall_through_contact": "t <= press ? approach : t",
        "contact_only_reveal": "t === press ? approach : t",
    }.get(motion)
    if pose is not None:
        drawing = drawing.replace("keyState(hand, t)", f"keyState(hand, {pose})")
    renderer.write_text(
        drawing.replace(
            "  circle(x,y,handRadius,paper);",
            f"""  circle(x,y,handRadius,paper);
  if (t >= {caption_start} && t <= 18) {{
    ctx.fillStyle = '#000';
    ctx.fillRect(90, 480, 260, 64);
    ctx.fillStyle = '#fff';
    ctx.font = 'bold 26px sans-serif';
    ctx.fillText('Turn the lamp on', 109, 520);
  }}""",
        )
    )

    report = _tick_report(runner, preview)
    caption_frame = max(17, caption_start)
    expected = [("occluded", "hand", "contact", caption_frame, caption_frame * 1000 // 30)]
    if caption_start == 16:
        expected.insert(0, ("occluded", "hand", "start", 16, 533))
    if motion in ("stall", "reveal_pair", "stall_through_contact"):
        expected.append(("frozen", "hand", "contact", 19, 633))
    elif motion == "single_reveal":
        expected.append(("insufficient_evidence", "hand", "contact", 19, 633))
    elif motion == "contact_only_reveal":
        expected.insert(0, ("insufficient_evidence", "hand", "contact", 30, 1000))
    assert report["status"] == "warning"
    locations = [(f["code"], f["subject"], f["phase"], f["frame"], f["time_ms"]) for f in report["findings"]]
    assert locations == expected
    for finding in report["findings"]:
        assert _decode_picture(_evidence(preview, finding)) == _decode_picture(
            preview / "clip/preview.mp4", "-vf", rf"select=eq(n\,{finding['frame']})"
        )


@pytest.mark.skipif(not os.environ.get("REEL_TEST_B3"), reason="Needs the optional local B3 runtime")
@pytest.mark.parametrize(
    ("scenario", "code", "subject", "frame", "time_ms"),
    [
        ("covered", "occluded", "hand", 30, 1000),
        ("clipped", "out_of_frame", "switch", 44, 1466),
        ("frozen", "frozen", "hand", 30, 1000),
        ("pan", "frozen", "hand", 30, 1000),
        ("covered_contact", "occluded", "hand", 30, 1000),
        ("late_caption", "occluded", "hand", 31, 1033),
        ("snap_reach", "frozen", "hand", 19, 633),
        ("snap_release", "frozen", "hand", 36, 1200),
        ("clipped_output", "out_of_frame", "switch", 44, 1466),
        ("diagonal", "out_of_frame", "switch", 44, 1466),
    ],
)
def test_action_review_on_b3_canvas(
    channel: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    code: str,
    subject: str,
    frame: int,
    time_ms: int,
) -> None:
    runner = setup_preview(tmp_path, monkeypatch, press_ms=990)
    video = channel / "videos/lamp"
    preview = video / "artifacts/preview"
    renderer = channel / "packs/stickman-b3/draw.mjs"
    original = renderer.read_text()
    modified = original
    if scenario == "clipped":
        modified = (
            modified.replace(
                "const button = {x: 346, y: 422, w: 41, h: 46};",
                """
const buttonBase = {x: 346, y: 422, w: 41, h: 46};
const switchAt = frame => frame >= release ? {...buttonBase, x: 519} : buttonBase;
""",
            )
            .replace(
                "  const lit = lampIsLit(frame);",
                "  const lit = lampIsLit(frame);\n  const button = switchAt(frame);",
            )
            .replace(
                "  const lit = lampIsLit(t);", "  const lit = lampIsLit(t);\n  const button = switchAt(t);"
            )
        )
    elif scenario in ("frozen", "pan", "snap_reach", "snap_release"):
        # Freeze only the photographed character. The plan, lamp and cue stay unchanged.
        pose = {
            "snap_reach": "t < press ? approach : t",
            "snap_release": "t > press && t < release ? press : t",
        }.get(scenario, "approach")
        modified = modified.replace("keyState(hand, t)", f"keyState(hand, {pose})")
        if scenario in ("pan", "snap_reach"):
            modified = modified.replace(
                "  line(unlit, 4, [ground.left,ground.y], [ground.right,ground.y]);",
                "  ctx.save();\n  ctx.translate(-2 * (t - press), t - press);\n"
                "  line(unlit, 4, [ground.left,ground.y], [ground.right,ground.y]);",
            ).replace("  circle(x,y,handRadius,paper);", "  circle(x,y,handRadius,paper);\n  ctx.restore();")
    elif scenario in ("clipped_output", "diagonal"):
        y = 550 if scenario == "diagonal" else 422
        modified = modified.replace(
            "shape(button.x,button.y", f"shape(t >= release ? 519 : button.x,t >= release ? {y} : button.y"
        )
    overlay = {
        "covered": """
  if (t >= press && t < press + 4) {
    ctx.fillStyle = '#000';
    ctx.fillRect(90, 412, 260, 64);
    ctx.fillStyle = '#fff';
    ctx.font = 'bold 26px sans-serif';
    ctx.fillText('Turn the lamp on', 109, 452);
  }
""",
        "covered_contact": """
  if (t === press) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(341, 420, 12, 50);
    ctx.clip();
    ctx.fillStyle = '#000';
    ctx.fillRect(341, 420, 12, 50);
    ctx.fillStyle = '#fff';
    ctx.font = 'bold 24px sans-serif';
    ctx.fillText('I', 343, 440);
    ctx.restore();
  }
""",
        "frozen": """
  ctx.fillStyle = '#000';
  ctx.fillRect(40, 790, 460, 100);
  ctx.fillStyle = '#fff';
  ctx.font = 'bold 26px sans-serif';
  ctx.fillText(t < press ? 'Reach for the switch' : 'The lamp comes on', 65, 850);
  for (let y = t % 3; y < 960; y += 3) {
    ctx.fillStyle = t % 2 ? '#ffffff13' : '#00000013';
    ctx.fillRect(0, y, 540, 1);
  }
""",
    }.get({"snap_reach": "frozen", "late_caption": "covered"}.get(scenario, scenario))
    if overlay and scenario == "late_caption":
        overlay = overlay.replace("t >= press && t < press + 4", "t > press && t <= press + 4")
    if overlay:
        modified = modified.replace(
            "  writeFileSync(join(directory, String(t)", overlay + "  writeFileSync(join(directory, String(t)"
        )
    renderer.write_text(modified)

    report = _tick_report(runner, preview)

    assert report["status"] == "warning"
    assert [(f["code"], f["subject"], f["frame"], f["time_ms"]) for f in report["findings"]] == [
        (code, subject, frame, time_ms)
    ]
    clip = preview / "clip/preview.mp4"
    image = _evidence(preview, report["findings"][0])
    assert _decode_picture(image) == _decode_picture(clip, "-vf", rf"select=eq(n\,{frame})")
    ignored = subprocess.run(
        ["git", "check-ignore", "--", str(image)], cwd=video, capture_output=True, check=False
    )
    assert ignored.returncode == 0, ignored.stderr

    if scenario == "covered":
        # Keep the failing render in the temporary fixture for independent playback.
        shutil.copytree(preview, tmp_path / "before-correction")
        # Also retime the approach without moving the recording's contact cue.
        renderer.write_text(original.replace("approach = press - 14", "approach = press - 18"))
        corrected = _tick_report(runner, preview)
        assert corrected["status"] == "clear"
        assert corrected["findings"] == []
        assert corrected["video_sha256"] != report["video_sha256"]
        assert not image.exists()
