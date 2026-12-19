"""Check drawing data before promotion and compose the three captioned stills."""

import json
import os
import re
import subprocess
import sys
from hashlib import file_digest, sha256
from html import escape
from pathlib import Path

from scene_plan import sample_scenes, timeline, unique_object
from video_format import Layout, video_format
from voice import verify_recording

PALETTES = {
    "hook": ("#2542bf", "#40d8ff"),
    "mechanism": ("#391c90", "#dd64fa"),
    "payoff": ("#006b85", "#54efc2"),
}


SEGMENT_COORDINATES = {"L": 2, "Q": 4, "C": 6}
COORDINATE = re.compile(r"[0-9]{1,3}|1000")


def checked_path(value: object) -> tuple[str, bool]:
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("Expected a closed path up to 8192 characters.")
    tokens = value.split()
    if len(tokens) < 7 or tokens[0] != "M" or tokens[-1] != "Z":
        raise ValueError("Start each path with M and close with Z.")
    i = 0
    origin_x = origin_y = dx = dy = 0
    may_fill = False
    # If every endpoint and control point lies on one line, so does the closed
    # path. Non-collinearity is only necessary; don't guess at winding or area.
    while i < len(tokens) - 1:
        count = 2 if i == 0 else SEGMENT_COORDINATES.get(tokens[i])
        if count is None or i + count >= len(tokens) - 1:
            raise ValueError("Expected an explicit L, Q or C segment and all its coordinates.")
        for j in range(i + 1, i + count + 1, 2):
            x, y = tokens[j], tokens[j + 1]
            if not COORDINATE.fullmatch(x) or not COORDINATE.fullmatch(y):
                raise ValueError("Expected integer coordinates in the range 0–1000.")
            if i == 0:
                origin_x, origin_y = int(x), int(y)
            elif not may_fill:
                px, py = int(x) - origin_x, int(y) - origin_y
                if dx or dy:
                    may_fill = dx * py != dy * px
                else:
                    dx, dy = px, py
        i += count + 1
    return " ".join(tokens), may_fill


def drawings(contents: bytes) -> dict[str, str]:
    art = json.loads(contents, object_pairs_hook=unique_object)
    if not isinstance(art, dict) or art.keys() != PALETTES.keys():
        raise ValueError("Art must contain exactly hook, mechanism and payoff.")
    pictures = {}
    for name, layers in art.items():
        if not isinstance(layers, list) or not 1 <= len(layers) <= 160:
            raise ValueError(f"Expected 1–160 paths for {name}.")
        shapes = []
        may_fill = False
        for layer in layers:
            if not isinstance(layer, list) or len(layer) != 2:
                raise ValueError(f"Expected [fill, path] in {name}.")
            fill, path = layer
            if not isinstance(fill, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", fill):
                raise ValueError(f"Expected a literal #RRGGBB fill in {name}.")
            shape, path_may_fill = checked_path(path)
            shapes.append(f'<path fill="{fill}" d="{shape}"/>')
            may_fill |= path_may_fill
        if not may_fill:
            raise ValueError(f"Expected at least one path that can enclose a filled region in {name}.")
        pictures[name] = "\n".join(shapes)
    return pictures


def measure(beats: dict[str, str], canvas: Layout) -> dict[str, tuple[int, list[float]]]:
    # Use the same AppKit font and fitting loop as the clip, including wide Vietnamese glyphs.
    payload = json.dumps({"layout": canvas._asdict(), "beats": beats})
    output = subprocess.check_output(
        ["osascript", "-l", "JavaScript", "raster.js", "measure", payload],
        cwd=Path.cwd(),
        shell=False,
    )
    measurements: dict[str, tuple[int, list[float]]] = json.loads(output)
    return measurements


def render(canvas: Layout) -> None:
    inputs = {name: Path(path) for name, path in json.loads(os.environ["REEL_INPUTS"]).items()}
    # Bind the exact bytes checked and rendered, even if an input is replaced and restored.
    snapshots = {name: inputs.pop(name).read_bytes() for name in ("art", "beats", "scene-list", "subtitles")}
    scenes = timeline(snapshots["scene-list"], snapshots["subtitles"])
    beats = json.loads(snapshots["beats"], object_pairs_hook=unique_object)
    if not isinstance(beats, dict) or beats.keys() != PALETTES.keys():
        raise ValueError("beats.json: expected exactly hook, mechanism and payoff.")
    captions = {}
    for role, number in sample_scenes(len(scenes)).items():
        scene = scenes[number - 1]
        caption = scene["data"]["caption"]
        if beats[role] != caption:
            raise ValueError(f"beats.json: {role} does not match {scene['id']}.")
        captions[role] = caption

    pictures = drawings(snapshots["art"])
    hashes = {name: sha256(contents).hexdigest() for name, contents in snapshots.items()}
    for name, path in inputs.items():
        with path.open("rb") as stream:
            hashes[name] = file_digest(stream, "sha256").hexdigest()
    verify_recording(hashes["voice"])
    metadata = json.dumps(hashes, sort_keys=True)
    width, height, art_x, art_y, card_x, card_y, card_width, card_height, radius = canvas
    # Keep the portable Short preview on hosts without the AppKit renderer.
    measured = measure(captions, canvas) if sys.platform == "darwin" or width > height else {}
    for name, (top, bottom) in PALETTES.items():
        lines = captions[name].split("\n")
        labels = []
        if measured:
            size, widths = measured[name]
        else:
            size = min(68, 1280 // max(map(len, lines)))
        x = card_x + card_width // 2
        card = f'x="{card_x}" y="{card_y}" width="{card_width}" height="{card_height}" rx="{radius}"'
        for index, line in enumerate(lines):
            y = card_y + card_height // 2 + 22 + 82 * index - 41 * (len(lines) - 1)
            fit = f' textLength="{widths[index]}" lengthAdjust="spacingAndGlyphs"' if measured else ""
            labels.append(f'<text x="{x}" y="{y}" font-size="{size}"{fit}>{escape(line)}</text>')
        frame = f'''<svg xmlns="http://www.w3.org/2000/svg"
  width="{width}" height="{height}" viewBox="0 0 {width} {height}">
<metadata>{metadata}</metadata>
<defs><linearGradient id="sky" x2="0" y2="1">
<stop stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/>
</linearGradient></defs>
<rect width="{width}" height="{height}" fill="url(#sky)"/>
<circle cx="{art_x + 500}" cy="{art_y + 500}" r="480" fill="white" opacity=".16"/>
<g transform="translate({art_x} {art_y})">{pictures[name]}</g>
<rect {card} fill="#171340" fill-opacity=".92"/>
<g text-anchor="middle" fill="white" font-family="Arial, sans-serif" font-weight="bold">
{"".join(labels)}
</g>
</svg>'''
        Path(os.environ["REEL_STAGING"], f"{name}.svg").write_text(frame, encoding="utf-8")


if __name__ == "__main__":
    checking = sys.argv[1:] == ["check"]
    try:
        if checking:
            try:
                drawings(Path(os.environ["REEL_ARTIFACT"]).read_bytes())
            except IsADirectoryError:
                sys.exit("Invalid art.json: expected a JSON file, not a directory.")
        else:
            render(video_format(sys.argv[1:]).layout)
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        print(f"Cannot prepare style board: {error}", file=sys.stderr)
        sys.exit(2 if checking and isinstance(error, OSError) else 1)
