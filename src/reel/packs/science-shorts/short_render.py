"""Rasterize only the exact caption and frame interval reviewed for this Short scene."""

import base64
import json
import os
import subprocess
import sys
from contextlib import chdir
from hashlib import sha256
from importlib.abc import InspectLoader
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import TYPE_CHECKING

from scene_plan import unique_object
from scenes import checked_layers, compact
from style import PALETTES
from video_format import Layout, video_format

if TYPE_CHECKING:
    from caption_style import Plate


class _OverlayLoader(InspectLoader):
    """Compile the approved source in memory, never consulting the pack's bytecode cache."""

    def __init__(self, source: bytes) -> None:
        self.source = source

    def get_source(self, fullname: str) -> str:
        return self.source.decode("utf-8")


def renderer_recipe(canvas: Layout, raster: bytes, overlay: bytes) -> bytes:
    """Shared by style, preparation and the last check before rasterization."""
    return compact(
        {
            "layout": canvas._asdict(),
            "palettes": PALETTES,
            "raster.js": sha256(raster).hexdigest(),
            "render.py": sha256(overlay).hexdigest(),
            "short_render.py": sha256(Path("short_render.py").read_bytes()).hexdigest(),
        }
    )


def checked_item(recipe: bytes) -> tuple[bytes, bytes, int]:
    inputs = json.loads(os.environ["REEL_INPUTS"])
    # Read only the generated metadata literal. Never interpret the SVG as XML or code.
    hook = Path(inputs["hook"]).read_bytes()
    literal = hook.partition(b"<metadata>")[2].partition(b"</metadata>")[0]
    metadata = json.loads(literal, object_pairs_hook=unique_object)
    if sha256(recipe).hexdigest() != metadata.get("renderer-recipe"):
        raise ValueError("Current renderer or layout differs from the approved renderer recipe.")
    timing = Path(inputs["timing"]).read_bytes()
    if sha256(timing).hexdigest() != metadata["caption-timing"]:
        raise ValueError("Scene timing differs from the approved caption plan.")
    raw = Path(os.environ["REEL_ITEM"]).read_bytes()
    item = json.loads(raw, object_pairs_hook=unique_object)
    data = item["data"]
    first = 0
    for row in json.loads(timing):
        if row["id"] == item["id"]:
            if any(data.get(key) != value for key, value in row["data"].items()):
                break
            presentation = Path(inputs["caption-presentation"]).read_bytes()
            if sha256(presentation).hexdigest() != metadata["caption-presentation"]:
                raise ValueError("Caption presentation differs from the approved preview.")
            return raw, presentation, first
        first += row["data"]["frames"]
    raise ValueError(f"{item['id']} differs from the approved caption plan.")


def _kinetic(item: bytes, plates: list["Plate"], first: int, canvas: Layout, renderer: ModuleType) -> None:
    scene = json.loads(item)["data"]
    scene["layers"] = checked_layers(scene["layers"])
    scene["sky"] = PALETTES[scene["palette"]]
    scene["layout"] = canvas._asdict()
    Path("scene.json").write_bytes(compact(scene))
    subprocess.run(["osascript", "-l", "JavaScript", "raster.js"], cwd=Path.cwd(), shell=False, check=True)
    still = ["-loop", "1", "-framerate", "30", "-i"]
    inputs = [*still, "off.png"]
    overlays: list[str] = []
    cursor = scene["on"]
    for plate in plates:
        start = max(0, plate["first"] - first)
        end = min(scene["frames"], plate["stop"] - first)
        if start >= end:
            continue
        if start != cursor:
            raise ValueError("Kinetic presentation does not cover the approved caption interval.")
        cursor = end
        number = len(overlays) + 1
        path = Path(f"plate-{number}.png")
        path.write_bytes(base64.b64decode(plate["png"], validate=True))
        inputs.extend([*still, path.name])
        source = "[0:v]" if number == 1 else f"[v{number - 1}]"
        overlays.append(
            f"{source}[{number}:v]overlay={canvas.card_x}:{canvas.card_y}:"
            f"enable='between(n,{start},{end - 1})'[v{number}]"
        )
    if cursor != scene["off"]:
        raise ValueError("Incomplete kinetic caption interval.")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            *inputs,
            "-filter_complex",
            ";".join(overlays),
            "-map",
            f"[v{len(overlays)}]",
            "-frames:v",
            str(scene["frames"]),
            "-an",
            "-c:v",
            "libx264",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-movflags",
            "+faststart",
            "clip.mp4",
        ],
        cwd=Path.cwd(),
        shell=False,
        check=True,
    )
    renderer.verify(Path.cwd(), scene["frames"], canvas)
    Path("clip.mp4").replace(Path(os.environ["REEL_STAGING"], "clip.mp4"))


if __name__ == "__main__":
    try:
        canvas = video_format([]).layout
        raster = Path("raster.js").read_bytes()
        overlay = Path("render.py").read_bytes()
        item, presentation, first = checked_item(renderer_recipe(canvas, raster, overlay))
        # Reuse the already loaded style module (including the stamped palette).
        renderer = ModuleType("render")
        _OverlayLoader(overlay).exec_module(renderer)

        # The shared renderer resolves raster.js from its working directory.
        # Give it the verified bytes, not mutable paths back to the pack or collection.
        with TemporaryDirectory(dir=os.environ["REEL_STAGING"]) as scratch:
            snapshot = Path(scratch, "item.json")
            snapshot.write_bytes(item)
            Path(scratch, "raster.js").write_bytes(raster)
            os.environ["REEL_ITEM"] = str(snapshot)
            with chdir(scratch):
                checked = json.loads(presentation)
                if checked["style"] == "kinetic":
                    _kinetic(item, checked["plates"], first, canvas, renderer)
                elif checked["style"] == "plain":
                    renderer.render(canvas)
                else:
                    raise ValueError("Unknown caption style in the approved presentation.")
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot render scene: {error}")
