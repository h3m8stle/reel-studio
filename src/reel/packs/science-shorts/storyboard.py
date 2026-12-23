"""Bind a Short's editable visual intent to its existing style revision."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

from scene_plan import unique_object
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


def _storyboard(inputs: dict[str, str]) -> tuple[bytes, dict[str, Intent], str]:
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
    for scene in plan:
        identifier, data = scene["id"], scene["data"]
        intent = intents[identifier]
        lines.extend(
            (
                f"## {identifier} · {_time(data['start_ms'])}–{_time(data['end_ms'])}",
                f"Caption: {data['caption']}",
                f"Depiction: {intent['depiction']}",
                f"Focus: {intent['focus'] or '—'}",
                f"Takeaway: {intent['takeaway']}",
                "",
            )
        )
    return "\n".join(lines).encode(), intents, common


def _prepare(inputs: dict[str, str], staging: Path) -> None:
    approved = Path(inputs.pop("storyboard"))
    # Keep the exact same preparation and SVG reproduction as the other scene pipeline.
    subprocess.run(
        [sys.executable, "-B", "scenes.py", "prepare"],
        cwd=Path.cwd(),
        env={**os.environ, "REEL_INPUTS": json.dumps(inputs)},
        shell=False,
        check=True,
    )
    preview, intents, common = _storyboard(inputs)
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
        if sys.argv[1:] == ["style"]:
            render(video_format([]).layout)
            (output / "storyboard.md").write_bytes(_storyboard(sources)[0])
        elif sys.argv[1:] == ["prepare"]:
            _prepare(sources, output)
        else:
            raise ValueError("Expected style or prepare.")
    except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.CalledProcessError) as error:
        print(f"Cannot prepare storyboard: {error}", file=sys.stderr)
        sys.exit(
            2 if checking and isinstance(error, OSError) and not isinstance(error, IsADirectoryError) else 1
        )
