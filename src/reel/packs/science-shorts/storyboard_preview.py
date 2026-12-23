"""Collect the usual render list and preview exactly its ordered drawings and captions."""

import json
import os
import sys
from html import escape
from pathlib import Path
from typing import TypedDict

from scene_plan import Timing, unique_object
from scenes import collect
from style import PALETTES
from video_format import Layout, video_format

FPS = 30

PAGE_START = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Storyboard review</title>
<style>
body { font: 1rem/1.5 system-ui, sans-serif; max-width: 64rem; margin: auto; padding: 1rem; }
li { margin-block: 2rem; }
p { margin-block: .3rem; }
.caption { white-space: pre-wrap; overflow-wrap: anywhere; font-weight: bold; }
svg { display: block; width: auto; height: auto; max-width: 100%; max-height: 55vh; margin-block: .75rem; }
</style>
<main>
<h1>Storyboard review</h1>
<p>Times are absolute from the start of the video, calculated from frames at 30 fps and rounded to
milliseconds. Frame ranges include the first frame and exclude the last. Captions are shown beside the
artwork rather than typeset as in the final video.</p>
<ol>
"""


class Drawing(Timing):
    layers: list[list[str]]


class RenderItem(TypedDict):
    id: str
    data: Drawing


def interval(start: int, stop: int) -> str:
    return f"{start / FPS:.3f}–{stop / FPS:.3f} s (frames {start}–{stop})"


def scene_card(item: RenderItem, first: int, index: int, layout: Layout) -> str:
    scene = item["data"]
    caption = escape(scene["caption"])
    scene_id = escape(item["id"])
    top, bottom = PALETTES[scene["palette"]]
    sky_id = f"sky-{index}"
    # collect() checked the literal fills and normalized these paths to absolute M/L/Q/C/Z commands.
    paths = "\n".join(f'<path fill="{fill}" d="{shape}"/>' for fill, shape in scene["layers"])
    width, height, art_x, art_y, *_ = layout
    return f"""<li>
<h2>{scene_id}</h2>
<p>Scene: {interval(first, first + scene["frames"])}</p>
<p>Caption: {interval(first + scene["on"], first + scene["off"])}</p>
<p class="caption" lang="vi">{caption}</p>
<svg role="img" aria-label="Artwork for {scene_id}" width="{width}" height="{height}"
     viewBox="0 0 {width} {height}">
<defs><linearGradient id="{sky_id}" x2="0" y2="1">
<stop stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/>
</linearGradient></defs>
<rect width="{width}" height="{height}" fill="url(#{sky_id})"/>
<circle cx="{art_x + 500}" cy="{art_y + 500}" r="480" fill="white" opacity=".16"/>
<g transform="translate({art_x} {art_y})">
{paths}
</g>
</svg>
</li>
"""


def preview(staging: Path, layout: Layout) -> None:
    # Read the actual staged output that foreach render will consume after approval.
    contents = (staging / "render.json").read_bytes()
    items: list[RenderItem] = json.loads(contents, object_pairs_hook=unique_object)
    frame = 0
    with (staging / "storyboard.html").open("w", encoding="utf-8") as page:
        page.write(PAGE_START)
        for index, item in enumerate(items, 1):
            page.write(scene_card(item, frame, index, layout))
            frame += item["data"]["frames"]
        page.write("</ol>\n</main>\n</html>\n")


if __name__ == "__main__":
    try:
        canvas = video_format(sys.argv[1:]).layout
        staging = Path(os.environ["REEL_STAGING"])
        collect(json.loads(os.environ["REEL_INPUTS"]), staging)
        preview(staging, canvas)
    except (KeyError, TypeError, ValueError, OSError, RecursionError) as error:
        sys.exit(f"Cannot collect storyboard: {error}")
