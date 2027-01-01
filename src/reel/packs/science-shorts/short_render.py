"""Rasterize only the exact caption and frame interval reviewed for this Short scene."""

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

from scene_plan import unique_object
from scenes import compact
from style import PALETTES
from video_format import Layout, video_format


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


def checked_item(recipe: bytes) -> bytes:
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
    expected = next((row["data"] for row in json.loads(timing) if row["id"] == item["id"]), None)
    if expected is None or any(data.get(key) != value for key, value in expected.items()):
        raise ValueError(f"{item['id']} differs from the approved caption plan.")
    return raw


if __name__ == "__main__":
    try:
        canvas = video_format([]).layout
        raster = Path("raster.js").read_bytes()
        overlay = Path("render.py").read_bytes()
        item = checked_item(renderer_recipe(canvas, raster, overlay))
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
                renderer.render(canvas)
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot render scene: {error}")
