"""Bind a Short's editable visual intent to its existing style revision."""

import json
import os
import re
import subprocess
import sys
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import TypedDict

from scene_plan import Scene, frame, sample_scenes, timeline, unique_object
from scenes import LIST_BYTES, compact
from style import render
from video_format import video_format


class Intent(TypedDict):
    depiction: str
    focus: str
    takeaway: str


FIELDS = ("depiction", "focus", "takeaway")
EDIT_PREFIX = re.compile(r"(?<!\S)(scene-[0-9]{3})[ \t]+(depiction|focus|takeaway):")


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or len(value) > 500 or (value and not value.isprintable()):
        raise ValueError(f"Expected one plain-text line up to 500 characters for {field}.")
    text = value.strip()
    if not text and field != "focus":
        raise ValueError(f"Expected nonempty storyboard {field}.")
    return text


def _read_intent(path: Path) -> dict[str, Intent]:
    with path.open("rb") as stream:
        raw = stream.read(LIST_BYTES + 1)
    if len(raw) > LIST_BYTES:
        raise ValueError("Storyboard intent exceeds 1 MiB.")
    draft = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(draft, dict) or len(draft) < 3:
        raise ValueError("Expected a storyboard with at least three scenes.")
    intents = {}
    for scene, entry in draft.items():
        if not re.fullmatch(r"scene-[0-9]{3}", scene):
            raise ValueError(f"Invalid storyboard scene ID: {scene!r}.")
        if not isinstance(entry, dict) or entry.keys() != set(FIELDS):
            raise ValueError(f"Expected depiction, focus and takeaway for {scene}.")
        intents[scene] = Intent(
            depiction=_text(entry["depiction"], "depiction"),
            focus=_text(entry["focus"], "focus"),
            takeaway=_text(entry["takeaway"], "takeaway"),
        )
    return intents


def _apply_edits(intents: dict[str, Intent], direction: str) -> str:
    common = []
    seen = set()
    for line in direction.splitlines():
        directive = line.lstrip()
        match = EDIT_PREFIX.search(directive)
        if match is None and not directive.startswith("scene-"):
            common.append(line)
            continue
        if match is None or match.start() != 0 or EDIT_PREFIX.search(directive, match.end()):
            raise ValueError(
                "Put each storyboard edit on its own line in an art_direction YAML literal block (|)."
            )
        scene, field = match.groups()
        value = directive[match.end() :].lstrip(" ")
        if scene not in intents or (scene, field) in seen:
            raise ValueError(f"Unknown scene or duplicate storyboard edit: {scene} {field}.")
        seen.add((scene, field))
        text = _text(value, field)
        entry = intents[scene]
        if field == "depiction":
            entry["depiction"] = text
        elif field == "focus":
            entry["focus"] = text
        else:
            entry["takeaway"] = text
    return "\n".join(common).strip()


def _time(ms: int) -> str:
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02}:{seconds:02}.{millis:03}"


def _caption_inputs(inputs: dict[str, str], scratch: Path) -> list[Scene]:
    from caption_style import CaptionArea, presentation
    from plan import timestamp
    from short_captions import check_runtime, scene_cues, short_track
    from short_render import renderer_recipe

    from reel.captions import CaptionRevisionInputs

    check_runtime()
    raw = Path(inputs["scene-list"]).read_bytes()
    source = Path(inputs["subtitles"]).read_bytes()
    track = short_track(raw, source)
    planned = scene_cues(track)
    style = json.loads(os.environ["REEL_PARAMS"])["caption_style"]
    if style == "kinetic":
        from short_emphasis import kinetic_track

        scenes = json.loads(raw)
        alignment = Path(inputs["alignment"]).read_bytes()
        (scratch / "alignment").write_bytes(alignment)
        inputs["alignment"] = str(scratch / "alignment")
        track = kinetic_track(track, alignment, scenes[-1]["data"]["end_ms"])
    # Keep the shared scene reader's one-cue-per-drawing contract. Only this private
    # projection spans the pauses inside a held phrase; the exported SRT is untouched.
    cues = []
    for index, (scene, cue, original) in enumerate(
        zip(json.loads(raw), scene_cues(track), planned, strict=True), 1
    ):
        start = max(scene["data"]["start_ms"], cue.start_ms)
        end = min(scene["data"]["end_ms"], cue.end_ms)
        interval = f"{timestamp(start)} --> {timestamp(end)}"
        # Keep the drawing brief tied to the original scene, never to a reflowed plate.
        cues.append(f"{index}\n{interval}\n" + "\n".join(original.lines) + "\n")
    visual = "\n".join(cues).encode()
    items = timeline(raw, visual)
    timing = compact(items)
    canvas = video_format([]).layout
    raster = Path("raster.js").read_bytes()
    recipe = renderer_recipe(canvas, raster, Path("render.py").read_bytes())
    (scratch / "raster.js").write_bytes(raster)
    revision = CaptionRevisionInputs(
        layout=sha256(compact(canvas) + timing).hexdigest(),
        speech=json.loads(os.environ["REEL_PARAMS"])["recording_sha256"],
        renderer=sha256(recipe).hexdigest(),
    )
    area = CaptionArea(canvas.card_x, canvas.card_y, canvas.card_width, canvas.card_height, 30)
    checked = presentation(track, style, revision, area, frame, scratch)
    if "caption-presentation" in inputs:
        if Path(inputs["caption-presentation"]).read_bytes() != checked:
            raise ValueError("Caption presentation differs from the style preview. Review style again.")
    else:
        Path(os.environ["REEL_STAGING"], "presentation.json").write_bytes(checked)
    # style.py hashes these same snapshots into every SVG on both passes.
    for name, content in {
        "scene-list": raw,
        "source-subtitles": source,
        "subtitles": visual,
        "caption-timing": timing,
        "caption-presentation": checked,
        "renderer-recipe": recipe,
    }.items():
        path = scratch / name
        path.write_bytes(content)
        inputs[name] = str(path)
    return items


def _storyboard(inputs: dict[str, str], items: list[Scene]) -> tuple[bytes, dict[str, Intent], str]:
    plan = json.loads(Path(inputs["scene-list"]).read_bytes(), object_pairs_hook=unique_object)
    intents = _read_intent(Path(inputs["storyboard-intent"]))
    if intents.keys() != {scene["id"] for scene in plan}:
        raise ValueError("Storyboard IDs do not match the plan. Move intent.json aside, then tick again.")
    params = json.loads(os.environ["REEL_PARAMS"])
    direction = params["art_direction"]
    if not isinstance(direction, str):
        raise ValueError("art_direction must be text; use an empty string for no direction.")
    common = _apply_edits(intents, direction)
    lines = ["# Short storyboard", ""]
    if common:
        lines.extend(("General art direction:", common, ""))
    lines.extend(("Frame ranges at 30 fps include the first frame and exclude the last.", ""))
    first = 0
    for scene, item in zip(plan, items, strict=True):
        identifier, data = scene["id"], scene["data"]
        timing = item["data"]
        intent = intents[identifier]
        lines.extend(
            (
                f"## {identifier} · {_time(data['start_ms'])}–{_time(data['end_ms'])}",
                f"Scene frames: {first}–{first + timing['frames']}",
                f"Caption frames: {first + timing['on']}–{first + timing['off']}",
                f"Caption: {data['caption']}",
                f"Depiction: {intent['depiction']}",
                f"Focus: {intent['focus'] or '—'}",
                f"Takeaway: {intent['takeaway']}",
                "",
            )
        )
        first += timing["frames"]
    return "\n".join(lines).encode(), intents, common


def _portable_sizes(items: list[Scene]) -> dict[str, int]:
    if sys.platform == "darwin":
        return {}  # AppKit measures the actual glyphs.
    from short_captions import display_length

    sizes = {}
    for role, number in sample_scenes(len(items)).items():
        lines = items[number - 1]["data"]["caption"].split("\n")
        width = max(map(display_length, lines))
        if width != max(map(len, lines)):
            sizes[role] = min(68, 1280 // width)
    return sizes


def _sized_board(board: Path, size: int) -> bytes:
    return re.sub(rb'font-size="\d+"', f'font-size="{size}"'.encode(), board.read_bytes())


def _boards(inputs: dict[str, str], items: list[Scene], directory: Path) -> dict[str, bytes]:
    from caption_style import CaptionArea, Plate, preview

    plates: list[Plate] = json.loads(Path(inputs["caption-presentation"]).read_bytes()).get("plates", [])
    if not plates:
        return {
            role: _sized_board(directory / f"{role}.svg", size)
            for role, size in _portable_sizes(items).items()
        }
    result = {}
    canvas = video_format([]).layout
    area = CaptionArea(canvas.card_x, canvas.card_y, canvas.card_width, canvas.card_height, 30)
    for role, number in sample_scenes(len(items)).items():
        first = sum(item["data"]["frames"] for item in items[: number - 1])
        stop = first + items[number - 1]["data"]["frames"]
        board = (directory / f"{role}.svg").read_bytes()
        background, separator, _ = board.rpartition(b"<rect x=")
        if not separator:
            raise ValueError("Missing caption card in the style preview.")
        result[role] = background + preview(plates, first, stop, area) + b"\n</svg>"
    return result


def _prepare(inputs: dict[str, str], staging: Path, items: list[Scene], scratch: Path) -> None:
    approved = Path(inputs.pop("storyboard"))
    if json.loads(os.environ["REEL_PARAMS"])["caption_style"] == "kinetic" or _portable_sizes(items):
        # Compare the complete corrected preview before handing the shared preparation
        # command its unmodified boards. Never rewrite an owner-supplied SVG.
        samples = sample_scenes(len(items))
        sources = {key: value for key, value in inputs.items() if key not in samples}
        os.environ["REEL_INPUTS"] = json.dumps(sources)
        os.environ["REEL_STAGING"] = str(scratch)
        with chdir(scratch):
            render(video_format([]).layout)
        os.environ["REEL_STAGING"] = str(staging)
        for role, expected in _boards(inputs, items, scratch).items():
            board = scratch / f"{role}.svg"
            if Path(inputs[role]).read_bytes() != expected:
                raise ValueError(f"{role}.svg differs from the style samples. Review style again.")
            inputs[role] = str(board)
    # The shared preparation command launches style.py in its own working directory.
    # Keep both passes beside the stamped raster, without changing the Long commands.
    for name in ("scenes.py", "style.py", "scene_plan.py", "video_format.py", "voice.py"):
        copyfile(name, scratch / name)
    subprocess.run(
        [sys.executable, "-B", "scenes.py", "prepare"],
        cwd=scratch,
        env={**os.environ, "REEL_INPUTS": json.dumps(inputs)},
        shell=False,
        check=True,
    )
    preview, intents, common = _storyboard(inputs, items)
    if approved.read_bytes() != preview:
        raise ValueError("Storyboard differs from the style preview. Regenerate it and review style again.")
    path = staging / "briefs.json"
    briefs = json.loads(path.read_bytes())
    for item in briefs:
        item["data"].update(intents[item["id"]])
    contents = compact(briefs)
    if len(contents) > LIST_BYTES:
        raise ValueError("Drawing briefs with storyboard intent exceed 1 MiB.")
    path.write_bytes(contents)
    (staging / "art-direction.txt").write_text(common, encoding="utf-8")


if __name__ == "__main__":
    checking = sys.argv[1:] == ["check"]
    try:
        if checking:
            _read_intent(Path(os.environ["REEL_ARTIFACT"]))
            sys.exit(0)
        sources = json.loads(os.environ["REEL_INPUTS"])
        output = Path(os.environ["REEL_STAGING"])
        with TemporaryDirectory(dir=output) as directory:
            scratch = Path(directory)
            items = _caption_inputs(sources, scratch)
            if sys.argv[1:] == ["style"]:
                os.environ["REEL_INPUTS"] = json.dumps(sources)
                with chdir(scratch):
                    render(video_format([]).layout)
                for role, content in _boards(sources, items, output).items():
                    (output / f"{role}.svg").write_bytes(content)
                (output / "storyboard.md").write_bytes(_storyboard(sources, items)[0])
            elif sys.argv[1:] == ["prepare"]:
                _prepare(sources, output, items, scratch)
            else:
                raise ValueError("Expected style or prepare.")
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        print(f"Cannot prepare storyboard: {error}", file=sys.stderr)
        sys.exit(
            2 if checking and isinstance(error, OSError) and not isinstance(error, IsADirectoryError) else 1
        )
