"""Read the plan's caption and timing data for both preview and render."""

import json
import re
from typing import TypedDict
from unicodedata import category


class Timing(TypedDict):
    caption: str
    palette: str
    frames: int
    on: int
    off: int


class Scene(TypedDict):
    id: str
    data: Timing


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key {key!r}.")
        result[key] = value
    return result


def sample_scenes(count: int) -> dict[str, int]:
    # Match the frozen plan.py sample positions independently of palette iteration order.
    return {"hook": 1, "mechanism": (count + 1) // 2, "payoff": count}


def milliseconds(stamp: str) -> int:
    if not re.fullmatch(r"00:[0-5][0-9]:[0-5][0-9],[0-9]{3}", stamp):
        raise ValueError(f"Invalid SRT time: {stamp}")
    return int(stamp[3:5]) * 60000 + int(stamp[6:8]) * 1000 + int(stamp[9:])


def frame(ms: int) -> int:
    # First frame whose presentation time is at or after this absolute boundary.
    return (ms * 30 + 999) // 1000


def validate_caption(caption: object) -> None:
    if (
        not isinstance(caption, str)
        or caption.count("\n") > 1
        or not all(line.strip() for line in caption.split("\n"))
        or any(category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in caption if char != "\n")
    ):
        raise ValueError("Expected one or two nonempty caption lines without control characters.")
    # XML 1.0 also excludes these two code points, whose Unicode category is Cn.
    if "\ufffe" in caption or "\uffff" in caption:
        raise ValueError("Caption contains a character not allowed in SVG.")


def timeline(plan: bytes, subtitles: bytes) -> list[Scene]:
    scenes = json.loads(plan, object_pairs_hook=unique_object)
    srt = subtitles.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    cues = srt.removesuffix("\n").split("\n\n")
    if not isinstance(scenes, list) or len(scenes) < 3 or len(cues) != len(scenes):
        raise ValueError("Expected one SRT cue per planned scene and all three style samples.")
    samples = sample_scenes(len(scenes))
    result: list[Scene] = []
    previous = 0
    for number, (scene, cue) in enumerate(zip(scenes, cues, strict=True), 1):
        name = f"scene-{number:03}"
        data = scene["data"]
        start, end = data["start_ms"], data["end_ms"]
        index, interval, caption = cue.split("\n", 2)
        onset, offset = map(milliseconds, interval.split(" --> "))
        if (
            scene["id"] != name
            or index != str(number)
            or caption != data["caption"]
            or type(start) is not int
            or type(end) is not int
            or start != previous
            or not start <= onset < offset <= end
            or frame(onset) == frame(offset)
        ):
            raise ValueError(f"{name}: inconsistent scene or SRT cue with no visible frame.")
        validate_caption(caption)
        previous = end
        first = frame(start)
        timing = Timing(
            caption=caption,
            palette=min(samples, key=lambda role: abs(samples[role] - number)),
            frames=frame(end) - first,
            on=frame(onset) - first,
            off=frame(offset) - first,
        )
        result.append(Scene(id=name, data=timing))
    return result
