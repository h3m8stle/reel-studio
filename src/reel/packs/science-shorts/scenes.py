"""Prepare drawing briefs and join approved timing to checked drawings in plan order."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from scene_plan import timeline, unique_object
from style import PALETTES, checked_path

DRAWING_BYTES = 4096
LIST_BYTES = 1024 * 1024


def compact(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def drawing(path: Path) -> list[list[str]]:
    return checked_layers(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object))


def checked_layers(layers: object) -> list[list[str]]:
    if not isinstance(layers, list) or not 1 <= len(layers) <= 160:
        raise ValueError("Expected 1–160 layers in drawing.json.")
    if len(compact(layers)) > DRAWING_BYTES:
        raise ValueError("Simplify drawing.json to at most 4096 compact UTF-8 bytes.")
    may_fill = False
    for layer in layers:
        if not isinstance(layer, list) or len(layer) != 2:
            raise ValueError("Expected a [fill, path] pair.")
        fill, shape = layer
        if not isinstance(fill, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", fill):
            raise ValueError("Expected a literal #RRGGBB fill.")
        layer[1], path_may_fill = checked_path(shape)
        may_fill |= path_may_fill
    if not may_fill:
        raise ValueError("Expected at least one path that can enclose a filled region in drawing.json.")
    return layers


def prepare(inputs: dict[str, str], staging: Path, format_args: list[str]) -> None:
    boards = {role: Path(inputs.pop(role)) for role in PALETTES}
    # Compare the exact board recipe, never import or execute an edited SVG.
    with TemporaryDirectory(dir=staging) as scratch:
        # Retain exactly the text the drawing agent will read, not paths back to mutable originals.
        snapshots = {
            "art": staging / "samples.json",
            "script": staging / "context.md",
            "scene-list": Path(scratch, "scene-list"),
            "subtitles": Path(scratch, "subtitles"),
        }
        for name, snapshot in snapshots.items():
            snapshot.write_bytes(Path(inputs[name]).read_bytes())
            inputs[name] = str(snapshot)
        subprocess.run(
            [sys.executable, "-B", "style.py", *format_args],
            cwd=Path.cwd(),
            env={**os.environ, "REEL_INPUTS": json.dumps(inputs), "REEL_STAGING": scratch},
            shell=False,
            check=True,
        )
        for role, board in boards.items():
            if board.read_bytes() != Path(scratch, f"{role}.svg").read_bytes():
                raise ValueError(
                    f"{role}.svg differs from the style samples. Back up and move the edited SVG aside, "
                    "run reel tick to regenerate it, then inspect and approve the new style revision."
                )
        items = timeline(snapshots["scene-list"].read_bytes(), snapshots["subtitles"].read_bytes())
    metadata = compact(items)
    if len(metadata) + len(items) * (len(b',"layers":') + DRAWING_BYTES) > LIST_BYTES:
        raise ValueError("Scene list with 4096 bytes reserved per drawing exceeds 1 MiB. Use fewer scenes.")
    briefs = [
        {"id": item["id"], "data": {"caption": item["data"]["caption"], "palette": item["data"]["palette"]}}
        for item in items
    ]
    (staging / "briefs.json").write_bytes(compact(briefs))
    (staging / "timing.json").write_bytes(metadata)


def collect(inputs: dict[str, str], staging: Path, *, timing_bytes: bytes | None = None) -> None:
    manifest = Path(json.loads(os.environ["REEL_COLLECTIONS"])["drawing"])
    members = json.loads(manifest.read_bytes())["items"]
    if timing_bytes is None:
        timing_bytes = Path(inputs["timing"]).read_bytes()
    items = json.loads(timing_bytes, object_pairs_hook=unique_object)
    for item, member in zip(items, members, strict=True):
        if item["id"] != member["id"]:
            raise ValueError("Drawing collection is not in plan order.")
        item["data"]["layers"] = drawing(Path(member["path"]))
    contents = compact(items)
    if not items or len(contents) > LIST_BYTES:
        raise ValueError("Expected a nonempty render list up to 1 MiB.")
    (staging / "render.json").write_bytes(contents)


if __name__ == "__main__":
    checking = sys.argv[1:] == ["check"]
    try:
        if checking:
            drawing(Path(os.environ["REEL_ARTIFACT"]))
        else:
            inputs = json.loads(os.environ["REEL_INPUTS"])
            staging = Path(os.environ["REEL_STAGING"])
            if sys.argv[1] == "prepare":
                prepare(inputs, staging, sys.argv[2:])
            elif sys.argv[1:] == ["collect"]:
                collect(inputs, staging)
            else:
                raise ValueError("Expected prepare or collect.")
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        print(f"Cannot prepare scenes: {error}", file=sys.stderr)
        sys.exit(
            2 if checking and isinstance(error, OSError) and not isinstance(error, IsADirectoryError) else 1
        )
