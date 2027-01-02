"""Compile a lossless caption track into frame-addressed, reusable caption plates."""

import base64
import json
import subprocess
from collections.abc import Callable
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import NamedTuple, TypedDict

from reel.captions import CaptionRevisionInputs, CaptionTrack


class Plate(TypedDict):
    first: int
    stop: int
    emphasis: str
    png: str


class CaptionArea(NamedTuple):
    x: int
    y: int
    width: int
    height: int
    fps: int


def presentation(
    track: CaptionTrack,
    style: str,
    revision: CaptionRevisionInputs,
    area: CaptionArea,
    frame: Callable[[int], int],
    scratch: Path,
) -> bytes:
    if style == "plain":
        return json.dumps(
            {"style": style, "revision": track.present("stable", inputs=revision).revision}
        ).encode()
    if style != "kinetic":
        raise ValueError(f"Unknown caption style: {style!r}. Expected plain or kinetic.")
    source = Path("kinetic.js").read_bytes()
    revision = revision.model_copy(
        update={"renderer": sha256(revision.renderer.encode() + source).hexdigest()}
    )
    visual = track.present("emphasis", inputs=revision)
    if sum(c.emphasis is not None for c in visual.cues) != sum(len(g.targets) for g in track.groups):
        raise ValueError("kinetic requires verified timing inside the source cue")
    requests = []
    plates: list[Plate] = []
    accents = iter(c.emphasis for c in visual.cues if c.emphasis)
    cues = iter(visual.cues)
    for group, phrase in zip(track.groups, track.phrases, strict=True):
        focus = next(accents) if group.targets else None
        rows = [[line, "", ""] for line in phrase.lines]
        accent = ""
        if focus:
            line = phrase.lines[focus.line]
            accent = line[focus.start : focus.end]
            rows[focus.line] = [line[: focus.start], accent, line[focus.end :]]
        # Entry uses the same measured line geometry, with a small two-frame lift.
        for cue in cues:
            first, stop = frame(cue.start_ms), frame(cue.end_ms)
            active = cue.emphasis is not None
            for lift, end in ((5, min(first + 2, stop) if active else first), (0, stop)):
                if first < end:
                    requests.append({"rows": rows, "lift": lift, "active": active})
                    plates.append(Plate(first=first, stop=end, emphasis=accent if active else "", png=""))
                    first = end
            if cue.end_ms == phrase.end_ms:
                break
    (scratch / "kinetic.js").write_bytes(source)
    (scratch / "plates.json").write_bytes(json.dumps({"layout": area._asdict(), "states": requests}).encode())
    subprocess.run(["osascript", "-l", "JavaScript", "kinetic.js"], cwd=scratch, shell=False, check=True)
    for index, plate in enumerate(plates):
        plate["png"] = base64.b64encode((scratch / f"{index}.png").read_bytes()).decode("ascii")
    return json.dumps({"style": style, "revision": visual.revision, "plates": plates}).encode()


def preview(plates: list[Plate], first: int, stop: int, area: CaptionArea) -> bytes:
    """Loop one scene in the style SVG, using the very same PNGs and half-open frames as the clip."""
    images = []
    for plate in plates:
        start, end = max(first, plate["first"]), min(stop, plate["stop"])
        if start >= end:
            continue
        times = [0.0]
        values = ["visible" if start == first else "hidden"]
        if start > first:
            times.append((start - first) / (stop - first))
            values.append("visible")
        if end < stop:
            times.append((end - first) / (stop - first))
            values.append("hidden")
        images.append(
            f'<image x="{area.x}" y="{area.y}" width="{area.width}" '
            f'height="{area.height}" data-first="{start}" data-stop="{end}" '
            f'data-emphasis="{escape(plate["emphasis"])}" href="data:image/png;base64,{plate["png"]}">'
            f'<animate attributeName="visibility" calcMode="discrete" dur="{(stop - first) / area.fps}s" '
            f'keyTimes="{";".join(map(str, times))}" values="{";".join(values)}" repeatCount="indefinite"/>'
            "</image>"
        )
    return "\n".join(images).encode()
