"""Review the encoded reach, contact hold and release in the B3 lamp study."""

from __future__ import annotations

import json
import struct
import subprocess
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

WIDTH, HEIGHT = 540, 960
FRAME_BYTES = WIDTH * HEIGHT * 3
PLAN_LIMIT = 8192
CHANNEL_TOLERANCE = 20

Phase = Literal["start", "contact", "end"]
Subject = Literal["hand", "switch", "lamp"]
Code = Literal["occluded", "out_of_frame", "frozen", "insufficient_evidence"]
type _Box = tuple[int, int, int, int]
PHASES: tuple[Phase, ...] = ("start", "contact", "end")
SUBJECTS: tuple[Subject, ...] = ("hand", "switch", "lamp")


@dataclass(frozen=True)
class RenderedScene:
    clip: Path
    clip_sha256: str
    scene_id: str
    fps: int
    frame_count: int
    contact_frame: int


@dataclass(frozen=True)
class _Probe:
    bounds: _Box
    box: _Box
    rgb: tuple[int, int, int]

    def in_frame(self) -> bool:
        x, y, w, h = self.bounds
        return 0 <= x and x + w <= WIDTH and 0 <= y and y + h <= HEIGHT

    def shifted(self, offset: tuple[int, int]) -> _Probe:
        dx, dy = offset
        bx, by, bw, bh = self.bounds
        x, y, w, h = self.box
        return _Probe((bx + dx, by + dy, bw, bh), (x + dx, y + dy, w, h), self.rgb)


@dataclass(frozen=True)
class _GroundLine:
    left: int
    right: int
    y: int
    rgb: tuple[int, int, int]


@dataclass(frozen=True)
class _Checkpoint:
    phase: Phase
    frame: int
    time_ms: int
    subjects: dict[Subject, _Probe]


class _Finding(TypedDict):
    code: Code
    phase: Phase | None
    frame: int | None
    time_ms: int | None
    subject: Subject | None
    reason: str
    image: str | None


def _integers(value: object, size: int, low: int, high: int) -> list[int]:
    if not isinstance(value, list) or len(value) != size:
        raise ValueError("Invalid sampling patch.")
    result: list[int] = []
    for item in value:
        if type(item) is not int or not low <= item <= high:
            raise ValueError("Invalid sampling patch.")
        result.append(item)
    return result


def _probe(value: object) -> _Probe:
    if not isinstance(value, dict) or value.keys() != {"bounds", "box", "rgb"}:
        raise ValueError("Expected subject bounds, a sampling box, and an RGB signature.")
    bx, by, bw, bh = _integers(value["bounds"], 4, -4096, 4096)
    x, y, w, h = _integers(value["box"], 4, -4096, 4096)
    if not (1 <= w <= 64 and 1 <= h <= 64):
        raise ValueError("Expected a small sampling patch.")
    if not (bx <= x and x + w <= bx + bw and by <= y and y + h <= by + bh):
        raise ValueError("Sampling patch must be inside its subject bounds.")
    r, g, b = _integers(value["rgb"], 3, 0, 255)
    return _Probe((bx, by, bw, bh), (x, y, w, h), (r, g, b))


@dataclass(frozen=True)
class _Plan:
    ground: _GroundLine
    checkpoints: list[_Checkpoint]
    hold_end: int
    poses: dict[int, _Probe]


def _read_plan(path: Path, scene: RenderedScene) -> _Plan:
    with path.open("rb") as stream:
        data = stream.read(PLAN_LIMIT + 1)
    if len(data) > PLAN_LIMIT:
        raise ValueError("Sampling plan exceeds the size limit.")
    value: object = json.loads(data)
    if (
        not isinstance(value, dict)
        or value.keys() != {"scene_id", "ground", "checkpoints", "hold_end", "poses"}
        or value["scene_id"] != scene.scene_id
    ):
        raise ValueError("Expected the lamp study sampling plan.")
    reference: object = value["ground"]
    if not isinstance(reference, dict) or reference.keys() != {"line", "rgb"}:
        raise ValueError("Expected the static ground line reference.")
    left, right, y = _integers(reference["line"], 3, 0, HEIGHT - 1)
    if not left + 128 < right < WIDTH:
        raise ValueError("Invalid ground line reference.")
    r, g, b = _integers(reference["rgb"], 3, 0, 255)
    ground = _GroundLine(left, right, y, (r, g, b))
    samples: object = value["checkpoints"]
    if not isinstance(samples, list) or len(samples) != len(PHASES):
        raise ValueError("Expected three checkpoints.")
    checkpoints: list[_Checkpoint] = []
    contact = scene.contact_frame
    timing = {
        "start": (max(0, contact - scene.fps), contact),
        "contact": (contact, contact + 1),
        "end": (contact + 1, min(scene.frame_count, contact + scene.fps + 1)),
    }
    for phase, sample in zip(PHASES, samples, strict=True):
        if (
            not isinstance(sample, dict)
            or sample.keys() != {"phase", "frame", "subjects"}
            or sample["phase"] != phase
        ):
            raise ValueError("Expected start, contact and end checkpoints in order.")
        frame: object = sample["frame"]
        subjects: object = sample["subjects"]
        start, end = timing[phase]
        if type(frame) is not int or not start <= frame < end:
            raise ValueError("Checkpoint timing does not match the recording cue.")
        if not isinstance(subjects, dict) or subjects.keys() != set(SUBJECTS):
            raise ValueError("Expected three subject probes at each checkpoint.")
        probes = {name: _probe(subjects[name]) for name in SUBJECTS}
        checkpoints.append(_Checkpoint(phase, frame, frame * 1000 // scene.fps, probes))
    first, touch, last = checkpoints
    hold_end: object = value["hold_end"]
    if type(hold_end) is not int or not contact <= hold_end < last.frame:
        raise ValueError("Expected a contact hold ending before release.")
    frames = range(first.frame, last.frame + 1)
    poses: object = value["poses"]
    if not isinstance(poses, list) or len(poses) != len(frames):
        raise ValueError("Expected one hand pose per action frame.")
    path_by_frame = {n: _probe(pose) for n, pose in zip(frames, poses, strict=True)}
    if any(path_by_frame[p.frame] != p.subjects["hand"] for p in checkpoints) or any(
        path_by_frame[n] != touch.subjects["hand"] for n in range(contact + 1, hold_end + 1)
    ):
        raise ValueError("Hand path disagrees with the checkpoints or contact hold.")
    return _Plan(ground, checkpoints, hold_end, path_by_frame)


def _decode(media: Path, frames: range, ffmpeg: str) -> dict[int, memoryview]:
    # Use the renderer's CFR timeline. The blocking preview-clip check verifies
    # the stream dimensions, decoded count and rate before artifact promotion.
    command = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-xerror",
        "-err_detect",
        "explode",
        "-noautorotate",
        "-protocol_whitelist",
        "file",
        "-f",
        "mp4",
        "-i",
        media.name,
        "-map",
        "0:v:0",
        "-vf",
        f"trim=start_frame={frames.start}:end_frame={frames.stop},setpts=PTS-STARTPTS",
        "-frames:v",
        str(len(frames)),
        "-c:v",
        "rawvideo",
        "-threads:v",
        "1",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    result = subprocess.run(
        command,
        cwd=media.parent,
        shell=False,
        check=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    if result.returncode:
        detail = result.stderr[-240:].decode(errors="replace").strip()
        raise ValueError(f"Checkpoint decoder exited with status {result.returncode}: {detail}")
    if len(result.stdout) != len(frames) * FRAME_BYTES:
        raise ValueError("Decoder did not return the complete action window.")
    raw = memoryview(result.stdout)
    return {number: raw[i * FRAME_BYTES : (i + 1) * FRAME_BYTES] for i, number in enumerate(frames)}


def _matches_fill(frame: memoryview, box: _Box, rgb: tuple[int, int, int]) -> bool:
    x, y, w, h = box
    r, g, b = rgb
    hits = 0
    # A majority well inside the intended fill tolerates YUV conversion and edge bleed.
    required = (2 * w * h + 2) // 3
    offsets = range(x * 3, (x + w) * 3, 3)
    for row in range(y * WIDTH * 3, (y + h) * WIDTH * 3, WIDTH * 3):
        for offset in offsets:
            pixel = row + offset
            if (
                abs(frame[pixel] - r) <= CHANNEL_TOLERANCE
                and abs(frame[pixel + 1] - g) <= CHANNEL_TOLERANCE
                and abs(frame[pixel + 2] - b) <= CHANNEL_TOLERANCE
            ):
                hits += 1
                if hits >= required:
                    return True
    return False


def _camera_offset(frame: memoryview, ground: _GroundLine) -> tuple[int, int] | None:
    # The long ground line is fixed in scene coordinates. Register translation,
    # not scale or rotation, and decline when its two ends cannot be verified.
    center = (ground.left + ground.right) // 2
    length = ground.right - ground.left
    rows: list[tuple[int, int]] = []
    for y in range(max(0, ground.y - 64), min(HEIGHT, ground.y + 65)):
        if not _matches_fill(frame, (center - length // 4, y, length // 2, 1), ground.rgb):
            continue
        left = center - length // 4
        right = center + length // 4
        while left > 0 and _matches_fill(frame, (left - 1, y, 1, 1), ground.rgb):
            left -= 1
        while right < WIDTH and _matches_fill(frame, (right, y, 1, 1), ground.rgb):
            right += 1
        if left > 0 and right < WIDTH and abs(right - left - length) <= 6:
            rows.append(((left + right) // 2 - center, y - ground.y))
    if not rows or rows[-1][1] - rows[0][1] > 6:
        return None
    return rows[len(rows) // 2]


def _displaced_prop_at_edge(frame: memoryview, probe: _Probe) -> bool:
    # A clipped switch or lamp leaves a contiguous chord of its fill. Reject
    # isolated pixels, long borders and thin lines without an interior patch.
    _, _, width, height = probe.bounds
    for vertical in (True, False):
        span, depth = (height, width) if vertical else (width, height)
        length, across = (HEIGHT, WIDTH) if vertical else (WIDTH, HEIGHT)
        for edge, step in ((0, 1), (across - 1, -1)):
            run = 0
            for pos in range(length + 1):
                x, y = (edge, pos) if vertical else (pos, edge)
                if pos < length and _matches_fill(frame, (x, y, 1, 1), probe.rgb):
                    run += 1
                    continue
                if span // 2 <= run <= span + 4 and run >= 6:
                    middle = pos - run // 2
                    inset = min(8, depth // 3)
                    inner = edge + step * inset
                    patch = (inner, middle - 3, 1, 6) if vertical else (middle - 3, inner, 6, 1)
                    if inset >= 2 and _matches_fill(frame, patch, probe.rgb):
                        return True
                run = 0
    return False


def _visible_at_edge(frame: memoryview, probe: _Probe) -> bool:
    bx, by, bw, bh = probe.bounds
    x, y, w, h = probe.box
    top, bottom = max(0, y), min(HEIGHT, y + h)
    left, right = max(0, x), min(WIDTH, x + w)
    edges = (
        (bx < 0 < bx + bw and top < bottom, (0, top, 1, bottom - top)),
        (bx < WIDTH < bx + bw and top < bottom, (WIDTH - 1, top, 1, bottom - top)),
        (by < 0 < by + bh and left < right, (left, 0, right - left, 1)),
        (by < HEIGHT < by + bh and left < right, (left, HEIGHT - 1, right - left, 1)),
    )
    return any(crossed and _matches_fill(frame, box, probe.rgb) for crossed, box in edges)


def _text_cover(frame: memoryview, box: _Box) -> bool:
    # Unlike the lamp study's navy and cream, near-black and near-white are
    # consistent with a dark subtitle backing and bright lettering (or reverse).
    # The card may cover the probe even when its last glyph ends to the left.
    # Look along the caption band but still require its treatment at the probe.
    x, y, w, h = box
    left, right = max(0, x - 64), min(WIDTH, x + w + 64)
    dark = light = crossing = 0
    for py in range(max(0, y - 20), min(HEIGHT, y + h + 20)):
        row = py * WIDTH * 3
        for px in range(left, right):
            i = row + px * 3
            if frame[i] <= 24 and frame[i + 1] <= 24 and frame[i + 2] <= 24:
                dark += 1
            elif frame[i] >= 234 and frame[i + 1] >= 234 and frame[i + 2] >= 234:
                light += 1
            else:
                continue
            if x <= px < x + w and y <= py < y + h:
                crossing += 1
            if dark >= 6 and light >= 6 and 4 * crossing >= w * h:
                return True
    return False


def _disjoint(a: _Probe, b: _Probe) -> bool:
    ax, ay, aw, ah = a.box
    bx, by, bw, bh = b.box
    return ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay


def _finding(
    code: Code, reason: str, checkpoint: _Checkpoint | None = None, subject: Subject | None = None
) -> _Finding:
    return {
        "code": code,
        "phase": checkpoint.phase if checkpoint else None,
        "frame": checkpoint.frame if checkpoint else None,
        "time_ms": checkpoint.time_ms if checkpoint else None,
        "subject": subject,
        "reason": reason,
        "image": None,
    }


def _hand_transition(
    checkpoint: _Checkpoint,
    frame: memoryview,
    expected: _Probe,
    previous: tuple[_Probe, memoryview, tuple[int, int]],
    offset: tuple[int, int],
) -> _Finding | None:
    prior, prior_frame, prior_offset = previous
    if not _disjoint(prior, expected):
        return _finding(
            "insufficient_evidence",
            "Hand pose patches overlap; motion cannot be verified.",
            checkpoint,
            "hand",
        )

    prior_here = prior.shifted(offset)
    expected_before = expected.shifted(prior_offset)
    if not prior_here.in_frame() or not expected_before.in_frame():
        return _finding(
            "insufficient_evidence", "Hand positions cannot be compared in frame.", checkpoint, "hand"
        )
    prior_remains = _matches_fill(frame, prior_here.box, prior.rgb)
    expected_already_present = _matches_fill(prior_frame, expected_before.box, expected.rgb)
    if prior_remains or expected_already_present:
        return _finding(
            "insufficient_evidence",
            "Hand fill matches at both positions in a sampled frame; motion cannot be verified.",
            checkpoint,
            "hand",
        )
    return None


def _inspect(
    ground: _GroundLine, checkpoints: list[_Checkpoint], samples: dict[int, memoryview]
) -> list[_Finding]:
    findings: list[_Finding] = []
    previous_hand: tuple[_Probe, memoryview, tuple[int, int]] | None = None
    for checkpoint in checkpoints:
        prior_hand, previous_hand = previous_hand, None
        frame = samples[checkpoint.frame]
        offset = _camera_offset(frame, ground)
        if offset is None:
            findings.append(
                _finding("insufficient_evidence", "Ground line could not be aligned.", checkpoint)
            )
            continue
        for name, planned in checkpoint.subjects.items():
            probe = planned.shifted(offset)
            if not probe.in_frame():
                if _visible_at_edge(frame, probe):
                    finding = _finding(
                        "out_of_frame", "Expected fill reaches the crossed edge.", checkpoint, name
                    )
                else:
                    finding = _finding(
                        "insufficient_evidence",
                        "Planned subject crosses the frame, but its fill is not visible at the edge.",
                        checkpoint,
                        name,
                    )
                findings.append(finding)
                continue
            expected_present = _matches_fill(frame, probe.box, probe.rgb)
            if name == "hand":
                if expected_present:
                    previous_hand = planned, frame, offset
                if expected_present and prior_hand is not None:
                    transition = _hand_transition(checkpoint, frame, planned, prior_hand, offset)
                    if transition is not None:
                        findings.append(transition)
                        continue
                if expected_present and checkpoint.phase == "contact":
                    switch = checkpoint.subjects["switch"].shifted(offset)
                    if switch.in_frame():
                        x, _, w, _ = probe.bounds
                        touch_x = (x + w + switch.bounds[0]) // 2
                        if _text_cover(frame, (touch_x - 4, probe.box[1], 8, probe.box[3])):
                            findings.append(
                                _finding(
                                    "occluded",
                                    "A text-like overlay crosses the hand–switch contact.",
                                    checkpoint,
                                    name,
                                )
                            )
            if expected_present:
                continue
            if _text_cover(frame, probe.box):
                findings.append(
                    _finding(
                        "occluded",
                        "Expected fill is missing where a text-like overlay crosses the patch.",
                        checkpoint,
                        name,
                    )
                )
            elif name != "hand" and _displaced_prop_at_edge(frame, probe):
                findings.append(
                    _finding("out_of_frame", "Missing prop fill matches at the frame edge.", checkpoint, name)
                )
            else:
                findings.append(
                    _finding(
                        "insufficient_evidence",
                        "Expected fill is missing; the cause is not visible in the patch.",
                        checkpoint,
                        name,
                    )
                )
    return findings


def _observe_hand(
    frame: memoryview,
    offset: tuple[int, int] | None,
    point: _Checkpoint,
    prior: _Probe,
    destination: _Probe,
) -> tuple[_Probe | None, _Finding | None]:
    if offset is None:
        return None, _finding("insufficient_evidence", "Ground line could not be aligned.", point)
    expected = point.subjects["hand"]
    probe = expected.shifted(offset)
    if not probe.in_frame():
        return None, _finding("insufficient_evidence", "Hand path leaves the picture.", point, "hand")
    previous = prior.shifted(offset)
    separate = _disjoint(prior, expected)
    if _matches_fill(frame, probe.box, probe.rgb):
        if not separate and previous.in_frame() and _matches_fill(frame, previous.box, previous.rgb):
            return prior, None
        return expected, None
    if _text_cover(frame, probe.box):
        return None, _finding("occluded", "Text-like overlay crosses the moving hand.", point, "hand")
    if not previous.in_frame() or not _matches_fill(frame, previous.box, previous.rgb):
        return None, _finding("insufficient_evidence", "Hand motion cannot be located.", point, "hand")
    if separate:
        target = destination.shifted(offset)
        if target.in_frame() and _matches_fill(frame, target.box, target.rgb):
            return None, _finding("insufficient_evidence", "Both hand poses are visible.", point, "hand")
    # An overlapping patch can keep the pose observable, but cannot prove lag.
    return prior, None


def _inspect_motion(
    scene: RenderedScene,
    plan: _Plan,
    start: _Checkpoint,
    end: _Checkpoint,
    samples: dict[int, memoryview],
) -> tuple[list[_Finding], _Probe | None]:
    first = plan.hold_end if start.phase == "contact" else start.frame
    destination = end.subjects["hand"]
    prior = plan.poses[first]
    last_pose: _Probe | None = None
    unconfirmed: _Checkpoint | None = None
    stall: _Checkpoint | None = None
    uninterrupted = True
    frozen_pose = None
    findings: list[_Finding] = []
    for number in range(first, end.frame + 1):
        expected = plan.poses[number]
        point = _Checkpoint(end.phase, number, number * 1000 // scene.fps, {"hand": expected})
        frame = samples[number]
        pose, defect = _observe_hand(frame, _camera_offset(frame, plan.ground), point, prior, destination)
        same_pose = pose is not None and pose == last_pose
        lagging = pose is not None and _disjoint(pose, expected)
        if unconfirmed is not None and not (same_pose and lagging):
            findings.append(
                _finding("insufficient_evidence", "Prior pose was visible only once.", unconfirmed, "hand")
            )
            unconfirmed = None
        if lagging:
            if same_pose:
                stall = stall or unconfirmed or point
                unconfirmed = None
                if number == end.frame:
                    frozen_pose = pose
                    # Keep the keyframe timestamp only for a stall without an intervening gap or recovery.
                    if uninterrupted:
                        stall = end
            else:
                unconfirmed = point
        if pose is None or (stall is not None and not (same_pose and lagging)):
            uninterrupted = False
        if pose is not None:
            prior = pose
        # Only the immediately preceding decoded observation may corroborate a pose.
        last_pose = pose
        if first < number < end.frame and defect is not None:
            findings.append(defect)
    if stall is not None:
        findings.append(_finding("frozen", "Hand remains behind its planned motion.", stall, "hand"))
    return findings, frozen_pose


def _write_png(path: Path, frame: memoryview) -> None:
    def chunk(kind: bytes, content: bytes) -> None:
        output.write(struct.pack(">I", len(content)))
        output.write(kind)
        output.write(content)
        output.write(struct.pack(">I", zlib.crc32(content, zlib.crc32(kind))))

    with path.open("wb") as output:
        output.write(b"\x89PNG\r\n\x1a\n")
        chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
        compressor = zlib.compressobj()
        stride = WIDTH * 3
        for row in range(0, FRAME_BYTES, stride):
            data = compressor.compress(b"\x00")  # PNG's unfiltered scanline marker.
            data += compressor.compress(frame[row : row + stride])
            if data:
                chunk(b"IDAT", data)
        chunk(b"IDAT", compressor.flush())
        chunk(b"IEND", b"")


def review_action(scene: RenderedScene, plan_path: Path, destination: Path, ffmpeg: str) -> None:
    """Write advisory findings and lossless snapshots of the encoded picture.

    A clear report supports the sampled action, not approval of the style.
    """
    findings, samples = _review_checkpoints(scene, plan_path, ffmpeg)

    destination.mkdir(parents=True, exist_ok=True)
    images: dict[int, str] = {}
    for finding in findings:
        number = finding["frame"]
        if number is not None and number in samples:
            if number not in images:
                image = f"{scene.scene_id}-{finding['phase']}-{number}.png"
                _write_png(destination / image, samples[number])
                images[number] = image
            finding["image"] = images[number]

    status = "clear"
    if findings:
        status = (
            "warning"
            if any(item["code"] != "insufficient_evidence" for item in findings)
            else "insufficient_evidence"
        )
    report = {
        "scene_id": scene.scene_id,
        "video_sha256": scene.clip_sha256,
        "status": status,
        "findings": findings,
    }
    (destination / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def _distinct_gaps(
    findings: list[_Finding],
    plan: _Plan,
    samples: dict[int, memoryview],
    frozen_endpoints: dict[int, _Probe],
) -> list[_Finding]:
    """Keep one image per uninterrupted loss, preferring a diagnosed checkpoint in that span."""
    gaps = {
        (number, finding["subject"])
        for finding in findings
        if finding["code"] == "insufficient_evidence" and (number := finding["frame"]) is not None
    }
    if not gaps:
        return findings
    for endpoint, pose in frozen_endpoints.items():
        gaps.discard((endpoint, "hand"))
        # A stall explains later missing poses only while the same hand is still visible.
        number = endpoint + 1
        while (number, "hand") in gaps:
            frame = samples[number]
            offset = _camera_offset(frame, plan.ground)
            if offset is None or not _disjoint(pose, plan.poses[number]):
                break
            prior = pose.shifted(offset)
            expected = plan.poses[number].shifted(offset)
            if (
                not prior.in_frame()
                or not expected.in_frame()
                or not _matches_fill(frame, prior.box, prior.rgb)
                or _matches_fill(frame, expected.box, expected.rgb)
            ):
                break
            gaps.remove((number, "hand"))
            number += 1
    keep = set()
    for first, subject in gaps:
        if (first - 1, subject) in gaps:
            continue
        last = first
        while (last + 1, subject) in gaps:
            last += 1
        representative = next((p.frame for p in plan.checkpoints if first <= p.frame <= last), first)
        keep.add((representative, subject))
    return [f for f in findings if f["code"] != "insufficient_evidence" or (f["frame"], f["subject"]) in keep]


def _review_checkpoints(
    scene: RenderedScene, plan_path: Path, ffmpeg: str
) -> tuple[list[_Finding], dict[int, memoryview]]:
    try:
        plan = _read_plan(plan_path, scene)
        checkpoints = plan.checkpoints
    except (OSError, ValueError, RecursionError):
        return [_finding("insufficient_evidence", "Renderer checkpoint plan is unreadable or invalid.")], {}
    try:
        frames = range(checkpoints[0].frame, checkpoints[-1].frame + 1)
        samples = _decode(scene.clip, frames, ffmpeg)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return [_finding("insufficient_evidence", str(error), checkpoint) for checkpoint in checkpoints], {}
    findings = _inspect(plan.ground, checkpoints, samples)
    start, contact, end = checkpoints
    for n in range(contact.frame + 1, plan.hold_end + 1):
        point = _Checkpoint("contact", n, n * 1000 // scene.fps, contact.subjects)
        for finding in _inspect(plan.ground, [point], samples):
            if finding["code"] == "insufficient_evidence" or not any(
                f["phase"] == "contact"
                and f["subject"] == finding["subject"]
                and f["code"] == finding["code"]
                for f in findings
            ):
                findings.append(finding)
    frozen_endpoints: dict[int, _Probe] = {}
    for before, after in ((start, contact), (contact, end)):
        motion, frozen_pose = _inspect_motion(scene, plan, before, after, samples)
        if frozen_pose is not None:
            frozen_endpoints[after.frame] = frozen_pose
        for defect in motion:
            if defect["code"] == "insufficient_evidence" or not any(
                f["subject"] == defect["subject"]
                and f["phase"] == after.phase
                and f["code"] == defect["code"]
                for f in findings
            ):
                findings.append(defect)
    return _distinct_gaps(findings, plan, samples, frozen_endpoints), samples
