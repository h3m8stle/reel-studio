"""Keep Vietnamese meaning units on one portrait card, even across scene cuts."""

import json
import os
import re
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from unicodedata import normalize

from scene_plan import frame, milliseconds, sample_scenes, unique_object, validate_caption
from science_shorts_runtime_identity import caption_identity

from reel.captions import CaptionCue, CaptionTrack

_UNITS = {"mặt ngoài", "mặt trong", "không khí", "hơi nước", "nhiệt độ", "áp suất"}
# Allow two characters beyond the planner's 24-character target to keep a unit intact.
_MAX_ROW = 26


def display_length(text: str) -> int:
    return len(normalize("NFC", text))


def _units(text: str) -> Iterator[tuple[int, int]]:
    # Compare canonical spellings, but measure every span on the untouched script.
    words = re.finditer(r"[\w\u0300-\u036f]+", text)
    for left, right in pairwise(words):
        start, end = left.start(), right.end()
        if normalize("NFC", text[start:end]).casefold() in _UNITS:
            yield start, end


def check_runtime() -> None:
    if caption_identity() != os.environ["REEL_RUNTIME_IDENTITY"]:
        raise ValueError("The installed caption contract changed. Run reel tick again.")


def short_track(plan: bytes, subtitles: bytes) -> CaptionTrack:
    scenes = json.loads(plan, object_pairs_hook=unique_object)
    srt = subtitles.decode().replace("\r\n", "\n").replace("\r", "\n")
    source = []
    for number, (scene, cue) in enumerate(zip(scenes, srt.removesuffix("\n").split("\n\n"), strict=True), 1):
        cue_number, interval, caption = cue.split("\n", 2)
        onset, offset = map(milliseconds, interval.split(" --> "))
        data = scene["data"]
        if (
            cue_number != str(number)
            or not data["start_ms"] <= onset < offset <= data["end_ms"]
            or frame(onset) == frame(offset)
        ):
            raise ValueError(f"scene-{number:03}: inconsistent scene or SRT cue with no visible frame.")
        validate_caption(caption)
        source.append((onset, offset, caption))
    groups: list[dict[str, object]] = []
    first = 0
    text = ""
    for index, (start, end, caption) in enumerate(source):
        line = caption.replace("\n", " ")
        if text:
            joined = f"{text} {line}"
            crosses = any(a < len(text) < b for a, b in _units(joined))
            # A short clause ending can stay up with its lead-in, but not across a sentence or pause.
            tail = (
                not text.endswith((".", "?", "!", ",", ";", ":"))
                and line.endswith((",", ";", ":", ".", "?", "!"))
                and len(line.split()) <= 2
                and end - start <= 700
                and start - source[index - 1][1] <= 300
                and display_length(joined) <= 49
            )
            if crosses or tail:
                merged = _group(joined, index - first + 1)
                if merged is not None:
                    groups[-1] = merged
                    text = joined
                    continue
                # The contract consumes whole source cues. A tail may stand alone,
                # but a protected boundary cannot be split or moved to another cue.
                if crosses:
                    raise ValueError(
                        f"scene-{first + 1:03} through scene-{index + 1:03}: caption cannot fit "
                        f"two {_MAX_ROW}-character rows without splitting a protected phrase."
                    )
        group = _group(line, 1)
        if group is None:
            raise ValueError(f"scene-{index + 1:03}: caption cannot fit two {_MAX_ROW}-character rows.")
        groups.append(group)
        first = index
        text = line
    return CaptionTrack.model_validate(
        {
            "source": [{"start_ms": start, "end_ms": end, "text": cue} for start, end, cue in source],
            "groups": groups,
        }
    )


def _group(text: str, count: int) -> dict[str, object] | None:
    spans = list(_units(text))
    breaks = []
    width = display_length(text)
    if width > 24:
        # Spaces are stable NFC boundaries. Pair each original cut with its display
        # position so protected spans and CaptionTrack offsets stay in source units.
        cuts = []
        for cut, char in enumerate(text):
            if char != " " or any(a < cut < b for a, b in spans):
                continue
            left = display_length(text[:cut])
            if max(left, width - left - 1) <= _MAX_ROW:
                cuts.append((abs(width - 2 * left), cut))
        if not cuts:
            return None
        breaks.append(min(cuts)[1])
    return {"cue_count": count, "breaks": breaks, "protected": [{"start": a, "end": b} for a, b in spans]}


def scene_cues(track: CaptionTrack) -> Iterator[CaptionCue]:
    # A cut changes the drawing, not the held caption or its absolute interval.
    for group, phrase in zip(track.groups, track.phrases, strict=True):
        for _ in range(group.cue_count):
            yield phrase


if __name__ == "__main__":
    from plan import plan

    check_runtime()
    plan()
    staging = Path(os.environ["REEL_STAGING"])
    scene_list = staging / "scenes.json"
    raw = scene_list.read_bytes()
    try:
        track = short_track(raw, (staging / "captions.srt").read_bytes())
    except ValueError as error:
        raise SystemExit(str(error)) from error
    scenes = json.loads(raw)
    for scene, cue in zip(scenes, scene_cues(track), strict=True):
        scene["data"]["caption"] = "\n".join(cue.lines)
    beats = {role: scenes[n - 1]["data"]["caption"] for role, n in sample_scenes(len(scenes)).items()}
    for name, value in (("scenes", scenes), ("beats", beats)):
        (staging / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8")
