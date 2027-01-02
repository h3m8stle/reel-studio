"""Show the approved caption plates over every collected Short drawing."""

import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from caption_style import CaptionArea, preview
from scene_plan import unique_object
from scenes import collect
from storyboard_preview import FPS, PAGE_START, RenderItem, scene_card
from storyboard_preview import preview as still_preview
from video_format import video_format


def storyboard(inputs: dict[str, str], staging: Path) -> None:
    canvas = video_format([]).layout
    hook = Path(inputs["hook"]).read_bytes()
    metadata = json.loads(
        hook.partition(b"<metadata>")[2].partition(b"</metadata>")[0], object_pairs_hook=unique_object
    )
    checked = Path(inputs["caption-presentation"]).read_bytes()
    if sha256(checked).hexdigest() != metadata["caption-presentation"]:
        raise ValueError("Caption presentation differs from the approved preview.")
    timing_bytes = Path(inputs["timing"]).read_bytes()
    if sha256(timing_bytes).hexdigest() != metadata["caption-timing"]:
        raise ValueError("Scene timing differs from the approved caption plan.")
    presentation = json.loads(checked)
    with TemporaryDirectory(dir=staging) as scratch:
        timing = Path(scratch, "timing.json")
        timing.write_bytes(timing_bytes)
        collect({**inputs, "timing": str(timing)}, staging)
    if presentation["style"] == "plain":
        still_preview(staging, canvas)
        return
    items: list[RenderItem] = json.loads((staging / "render.json").read_bytes())
    area = CaptionArea(canvas.card_x, canvas.card_y, canvas.card_width, canvas.card_height, FPS)
    header = PAGE_START.replace("default-src 'none';", "default-src 'none'; img-src data:;")
    header = header.partition("Captions are shown")[0] + "Each scene loops its reviewed captions.</p>\n<ol>\n"
    first = 0
    with (staging / "storyboard.html").open("w", encoding="utf-8") as page:
        page.write(header)
        for index, item in enumerate(items, 1):
            stop = first + item["data"]["frames"]
            overlay = preview(presentation["plates"], first, stop, area).decode()
            card = scene_card(item, first, index, canvas)
            page.write(card.replace("</svg>", overlay + "\n</svg>"))
            first = stop
        page.write("</ol>\n</main>\n</html>\n")


if __name__ == "__main__":
    try:
        staging = Path(os.environ["REEL_STAGING"])
        storyboard(json.loads(os.environ["REEL_INPUTS"]), staging)
    except (KeyError, TypeError, ValueError, OSError, RecursionError) as error:
        sys.exit(f"Cannot collect storyboard: {error}")
