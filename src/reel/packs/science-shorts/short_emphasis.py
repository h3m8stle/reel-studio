"""Choose a Short's emphasis spans from measured speech, independently of drawing them."""

import json
import re
from itertools import pairwise
from unicodedata import normalize

from plan import align, word_times
from scene_plan import frame, unique_object
from scenes import compact

from reel.captions import CaptionTrack

# These Short-specific terms are editorial additions to the planner's protected
# meaning units. They do not change the source cue, SRT, or plain style.
_KINETIC_UNITS = {"giọt nhỏ", "ngưng tụ"}
_WORD = re.compile(r"[\w\u0300-\u036f]+")


def _key(text: str) -> str:
    return normalize("NFC", text).casefold()


def _phrases(track: CaptionTrack) -> list[tuple[str, int, list[tuple[int, int]]]]:
    # Retain the planner's protected spans and hold any added term across a cue cut.
    result: list[tuple[str, int, list[tuple[int, int]]]] = []
    for cue, group in zip(track.phrases, track.groups, strict=True):
        text = " ".join(cue.lines)
        spans = [(span.start, span.end) for span in group.protected]
        count = group.cue_count
        if (
            result
            and _key(f"{result[-1][0].rsplit(maxsplit=1)[-1]} {text.split(maxsplit=1)[0]}").rstrip(".,!?;:")
            in _KINETIC_UNITS
        ):
            previous, n, prior = result.pop()
            spans = prior + [(a + len(previous) + 1, b + len(previous) + 1) for a, b in spans]
            text = previous + " " + text
            count += n
        result.append((text, count, spans))

    return [
        (
            text,
            count,
            sorted(
                set(spans)
                | {
                    (left.start(), right.end())
                    for left, right in pairwise(_WORD.finditer(text))
                    if _key(text[left.start() : right.end()]) in _KINETIC_UNITS
                }
            ),
        )
        for text, count, spans in result
    ]


def kinetic_track(track: CaptionTrack, evidence: bytes, duration_ms: int) -> CaptionTrack:
    words = [word for cue in track.source for word in cue.text.split()]
    alignment = json.loads(evidence, object_pairs_hook=unique_object)
    message = "kinetic requires verified timing for the emphasized word or phrase"
    if not isinstance(alignment, dict) or not alignment.get("heard_ms"):
        raise ValueError(message)
    heard = word_times(compact(alignment["heard_ms"]), duration_ms)
    anchors, speech = align(words, heard)
    estimated = alignment.get("estimated_words")
    if (
        not isinstance(estimated, list)
        or any(type(index) is not int for index in estimated)
        or estimated != [i + 1 for i in range(len(words)) if i not in anchors]
    ):
        raise ValueError(f"{message}: inconsistent alignment.json")
    groups = []
    offset = 0
    for text, count, spans in _phrases(track):
        tokens = list(re.finditer(r"\S+", text))
        targets = []
        if spans:
            # Accent the first meaningful phrase regardless of whether its timing
            # is available. Leave a cue with no such phrase quiet.
            a, b = spans[0]
            indices = [offset + i for i, token in enumerate(tokens) if token.start() < b and token.end() > a]
            if any(i not in anchors or speech[i].start_ms >= speech[i].end_ms for i in indices):
                raise ValueError(f"{message}: {text[a:b]}")
            start = speech[indices[0]].start_ms
            end = max(speech[i].end_ms for i in indices)
            if frame(start) >= frame(end):
                raise ValueError(f"{message}: {text[a:b]} has no visible frame")
            targets.append(dict(start=a, end=b, start_ms=start, end_ms=end, trusted=True))
        offset += len(tokens)
        cuts = []
        if len(_key(text)) > 22:
            choices = [
                (abs(len(_key(text[:i])) - len(_key(text[i + 1 :]))), i)
                for i, c in enumerate(text)
                if c == " "
                and not any(a < i < b for a, b in spans)
                and max(len(_key(text[:i])), len(_key(text[i + 1 :]))) <= 26
            ]
            # Character counts only choose a legal break. If none exists, AppKit
            # measures the intact row with the actual emphasis font.
            if choices:
                cuts.append(min(choices)[1])
        groups.append(
            {
                "cue_count": count,
                "breaks": cuts,
                "targets": targets,
                "protected": [{"start": a, "end": b} for a, b in spans],
            }
        )
    return CaptionTrack.model_validate({"source": track.source, "groups": groups})
