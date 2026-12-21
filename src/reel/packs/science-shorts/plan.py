"""Time approved narration against local Whisper words; don't rewrite the script."""

import json
import os
import re
import sys
import wave
from difflib import SequenceMatcher
from hashlib import file_digest
from pathlib import Path
from shutil import copyfileobj
from subprocess import PIPE, run
from tempfile import TemporaryFile
from textwrap import wrap
from typing import NamedTuple
from unicodedata import normalize

from script_text import read_script
from voice import verify_recording


class TimedWord(NamedTuple):
    text: str
    start_ms: int
    end_ms: int


def word_times(raw: bytes, duration_ms: int) -> list[TimedWord]:
    try:
        rows: object = json.loads(raw)
    except ValueError:
        sys.exit("Invalid JSON from Whisper. Check the local runtime.")
    if not isinstance(rows, list):
        sys.exit("Expected a list of Whisper word times.")
    heard: list[TimedWord] = []
    for row in rows:
        match row:
            case [str(text), int(start), int(end)] if (
                text.strip()
                and not isinstance(start, bool)
                and not isinstance(end, bool)
                and 0 <= start <= end <= duration_ms
                and (not heard or start >= heard[-1].start_ms)
            ):
                heard.append(TimedWord(text, start, end))
            case _:
                sys.exit("Invalid Whisper word times. Check the recording and local runtime.")
    return heard


def alignment_key(word: str) -> str:
    return "".join(c for c in normalize("NFC", word).casefold() if c.isalnum())


DIGITS = "không một hai ba bốn năm sáu bảy tám chín".split()
NUMBER_WORDS = {*DIGITS, "phẩy", "mười", "mươi", "trăm", "nghìn", "lẻ", "linh", "âm", "trừ"}
MILLILITRES = ["mi", "li", "lít"]
PUNCTUATION = ".,;:?!"
ENCLOSURES = {"(": ")", "[": "]", "{": "}", "“": "”", "‘": "’", "«": "»", '"': '"', "'": "'"}
AMBIGUOUS = "Ambiguous quantity: check for extra or misplaced words around the quantity in the take."


class Quantity(NamedTuple):
    first: int
    unit: int
    end: int
    split_decimal: bool = False

    def comparison_tokens(self, tokens: list[str]) -> list[str]:
        parts = tokens[self.first : self.end]
        parts[-1] = parts[-1].rstrip(PUNCTUATION)
        if self.split_decimal:
            return [parts[0] + parts[1], parts[2]]
        return parts


class MatchingText(NamedTuple):
    tokens: list[str]
    boundaries: set[int]
    enclosures: dict[tuple[int, int], str]

    def wrapper(self, span: Quantity) -> str | None:
        return self.enclosures.get((span.first, span.end))

    def has_separated_ml_unit(self, span: Quantity) -> bool:
        if span.end != span.unit:
            return False
        i = span.end
        while i < len(self.tokens) and not self.tokens[i]:
            i += 1
        return (
            i < len(self.tokens)
            and (i != span.end or i in self.boundaries)
            and self.tokens[i].rstrip(PUNCTUATION).casefold() == "ml"
        )


def quantities(text: MatchingText, *, expected: list[Quantity] | None = None) -> list[Quantity]:
    """Locate complete spans before alignment_key can collapse 0.5 into 05."""
    tokens, boundaries = text.tokens, text.boundaries
    spans: list[Quantity] = []
    reject_fragments = expected is None or bool(expected)
    next_row = 0
    for i, token in enumerate(tokens):
        if i < next_row:
            continue
        # Whisper can emit 0.5 mL as three rows. Join only for comparison;
        # both joins must be inside the same verified segment.
        if (
            expected is not None
            and i + 2 < len(tokens)
            and i + 1 not in boundaries
            and i + 2 not in boundaries
            and re.fullmatch(r"[0-9]", token)
            and re.fullmatch(r"\.[0-9]", tokens[i + 1])
            and tokens[i + 2].rstrip(PUNCTUATION) == "mL"
        ):
            # A standalone G2 number still needs its own exact literal row.
            target = expected[len(spans)] if len(spans) < len(expected) else None
            if target is not None and target.unit == target.end:
                spans.append(Quantity(i, i + 1, i + 1))
                continue
            next_row = i + 3
            spans.append(Quantity(i, i + 2, next_row, split_decimal=True))
        elif any(c.isdigit() for c in token):
            end = i + 1
            if (
                token[-1].isdigit()
                and end < len(tokens)
                and end not in boundaries
                and tokens[end].rstrip(PUNCTUATION).isalpha()
            ):
                end += 1
            spans.append(Quantity(i, i + 1, end))
        elif token.rstrip(PUNCTUATION).casefold() == "lít":
            unit = i
            if (
                i >= 2
                and i not in boundaries
                and i - 1 not in boundaries
                and [s.casefold() for s in tokens[i - 2 : i]] == ["mi", "li"]
            ):
                unit = i - 2
            first = unit
            # Never accept a suffix of mười hai, or consume the preceding sentence's không?
            while first and first not in boundaries and tokens[first - 1].casefold() in NUMBER_WORDS:
                first -= 1
            if first < unit:
                spans.append(Quantity(first, unit, i + 1))
            elif reject_fragments and boundaries and separated_spoken_ml(text, i):
                sys.exit("Unsupported quantity: keep the value and unit in the same quoted segment.")
    return spans


def separated_spoken_ml(text: MatchingText, last: int) -> bool:
    # A split reading must not disappear into ordinary word alignment, even
    # when both sides contain the same fragment. Skip only paired standalone marks.
    i = last
    for expected in ("li", "mi"):
        i -= 1
        while i >= 0 and not text.tokens[i]:
            i -= 1
        if i < 0 or text.tokens[i].casefold() != expected:
            return False
    i -= 1
    while i >= 0 and not text.tokens[i]:
        i -= 1
    return i >= 0 and text.tokens[i].casefold() in DIGITS and any(i < cut <= last for cut in text.boundaries)


def written_ml(parts: list[str]) -> bool:
    return parts[1:] == ["mL"] and re.fullmatch(r"[0-9](?:\.[0-9])?", parts[0]) is not None


def spoken_ml(parts: list[str]) -> str | None:
    """Return the exact decimal spelling, never a numeric approximation."""
    reading = [part.casefold() for part in parts]
    if reading[-3:] != MILLILITRES:
        return None
    match reading[:-3]:
        case [digit] if digit in DIGITS:
            return str(DIGITS.index(digit))
        case [whole, "phẩy", fraction] if whole in DIGITS and fraction in DIGITS:
            return f"{DIGITS.index(whole)}.{DIGITS.index(fraction)}"
    return None


def matching_tokens(words: list[str]) -> MatchingText:
    """Remove paired edge marks for comparison only, retaining their lexical boundaries."""
    tokens = [normalize("NFC", word) for word in words]
    boundaries: set[int] = set()
    enclosures: dict[tuple[int, int], str] = {}
    pending: list[tuple[int, str]] = []
    for i, token in enumerate(tokens):
        # Apostrophes within words are not delimiters. A standalone symmetric
        # quote closes the pending segment rather than starting another one.
        pos = 0
        while pos < len(token) and token[pos] in ENCLOSURES:
            mark = token[pos]
            if pending and ENCLOSURES[pending[-1][1]] == mark and not token[pos + 1 :].strip(PUNCTUATION):
                break
            pending.append((i, mark))
            pos += 1

        # Consume closing marks inside out, including e.g. mL).” and mL)”.
        end = len(token)
        while end > pos and (token[end - 1] in PUNCTUATION or token[end - 1] in ENCLOSURES.values()):
            end -= 1
        if end == len(token):
            continue
        closers = [mark for mark in token[end:] if mark not in PUNCTUATION]
        if not closers or len(closers) > len(pending):
            continue
        if any(ENCLOSURES[pending[-n][1]] != mark for n, mark in enumerate(closers, 1)):
            continue
        tokens[i] = token[:end]
        for _ in closers:
            first, opening = pending.pop()
            tokens[first] = tokens[first][1:]
            begin = first if tokens[first] else first + 1
            stop = i + 1 if tokens[i] else i
            enclosures[begin, stop] = opening
            boundaries.update((begin, stop))
    return MatchingText(tokens, boundaries, enclosures)


def quantity_matches(script: MatchingText, transcript: MatchingText) -> dict[int, tuple[int, int]]:
    """Map each protected G2 word to its own half-open interval of Whisper rows."""
    expected = quantities(script)
    actual = quantities(transcript, expected=expected)
    if not expected:
        # A digit in ordinary ASR prose is not itself evidence of an extra measurement.
        for span in actual:
            parts = span.comparison_tokens(transcript.tokens)
            if written_ml(parts) or spoken_ml(parts) is not None:
                sys.exit("Extra quantity: check the unexpected mL reading against G2 and the recording.")
        return {}
    if len(actual) > len(expected):
        sys.exit(AMBIGUOUS)
    for spans in (expected, actual):
        if any(span.first < spans[i - 1].end for i, span in enumerate(spans) if i):
            sys.exit(AMBIGUOUS)

    # Consume every span once, in order. Never case-fold a unit prefix or let
    # a numeric conflict fall through to ordinary substitution.
    matched: dict[int, tuple[int, int]] = {}
    for index, target in enumerate(expected):
        literal = target.comparison_tokens(script.tokens)
        value = literal[0]
        supported = written_ml(literal)
        if index < len(actual):
            source = actual[index]
            reading = source.comparison_tokens(transcript.tokens)
            if script.has_separated_ml_unit(target) or transcript.has_separated_ml_unit(source):
                sys.exit("Unsupported quantity: keep the value and unit in the same quoted segment.")
            if supported and (literal == reading or spoken_ml(reading) == value):
                matched[target.first] = (source.first, source.unit)
                matched[target.unit] = (source.unit, source.end)
                continue
            # Outside the grammar, don't relax a wrapper around the literal itself.
            if literal == reading and (
                spoken_ml(literal) is not None or script.wrapper(target) == transcript.wrapper(source)
            ):
                for offset in range(len(literal)):
                    row = source.first + offset
                    matched[target.first + offset] = (row, row + 1)
                continue
            if supported or target.unit > target.first + 1 or value.casefold() in DIGITS:
                sys.exit(f"Conflicting quantity: check the take against G2 ({' '.join(literal)}).")
        if not supported:
            sys.exit(f"Unsupported quantity at {value}: check for an exact literal transcription of G2.")
        sys.exit(f"Missing quantity: check the value and unit against G2 ({value} mL).")
    return matched


class Speech(NamedTuple):
    end_word: int
    start_ms: int
    end_ms: int


def align(words: list[str], heard: list[TimedWord]) -> tuple[set[int], dict[int, Speech]]:
    script_text = matching_tokens(words)
    heard_text = matching_tokens([word.text for word in heard])
    protected = quantity_matches(script_text, heard_text)
    script, transcript = script_text.tokens, heard_text.tokens
    reserved = {i for start, end in protected.values() for i in range(start, end)}
    # Match the surrounding prose independently, so moving a quantity to a
    # repeated instruction cannot force its neighbours to match the wrong row.
    prose = [i for i, token in enumerate(script) if token and i not in protected]
    rows = [i for i, token in enumerate(transcript) if token and i not in reserved]
    keys = [alignment_key(words[i]) for i in prose]
    matches = SequenceMatcher(None, keys, [alignment_key(heard[i].text) for i in rows], autojunk=False)
    aligned = protected.copy()
    speech: dict[int, Speech] = {}
    for tag, first, last, left, right in matches.get_opcodes():
        if tag == "equal":
            for i in range(first, last):
                if keys[i]:
                    row = rows[left + i - first]
                    aligned[prose[i]] = (row, row + 1)
        elif tag == "replace":
            speech[prose[first]] = Speech(
                prose[last - 1] + 1, heard[rows[left]].start_ms, heard[rows[right - 1]].end_ms
            )

    for i, (start, end) in protected.items():
        # Skip only standalone delimiters consumed by a verified pair.
        before, after = i - 1, i + 1
        while before >= 0 and not script[before]:
            before -= 1
        while after < len(script) and not script[after]:
            after += 1
        while start and not transcript[start - 1]:
            start -= 1
        while end < len(transcript) and not transcript[end]:
            end += 1
        if before < 0:
            if start != 0:
                sys.exit(AMBIGUOUS)
        elif before not in aligned or aligned[before][1] != start:
            sys.exit(AMBIGUOUS)
        if after == len(words):
            if end != len(heard):
                sys.exit(AMBIGUOUS)
        elif after not in aligned or aligned[after][0] != end:
            sys.exit(AMBIGUOUS)
    for i, (start, end) in aligned.items():
        speech[i] = Speech(i + 1, heard[start].start_ms, heard[end - 1].end_ms)
    return set(aligned), speech


def caption_lines(words: list[str]) -> list[str]:
    text = " ".join(words)
    lines = wrap(text, 24, break_on_hyphens=False)
    if len(lines) != 2:
        return lines
    # Balance the two lines so the last word doesn't sit alone on a phone screen.
    breaks = [i for i, char in enumerate(text) if char == " " and max(i, len(text) - i - 1) <= 24]
    split = min(breaks, key=lambda i: abs(len(text) - 2 * i))
    return [text[:split], text[split + 1 :]]


def timestamp(ms: int) -> str:
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"00:{minutes:02}:{seconds:02},{millis:03}"


def plan() -> None:
    root = Path(os.environ.get("REEL_WHISPER_HOME", ""))
    python = root / "runtime/bin/python"
    if not root.is_absolute() or not python.is_file():
        sys.exit("Set REEL_WHISPER_HOME and prepare the local faster-whisper runtime and checkpoint.")
    inputs = json.loads(os.environ["REEL_INPUTS"])
    stage = Path(os.environ["REEL_STAGING"])
    script = Path(inputs["script"]).read_text(encoding="utf-8")
    try:
        spoken = read_script(script).spoken
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", spoken):
            raise ValueError("Narration contains characters that cannot be displayed in SVG captions.")
        words = spoken.split()
    except ValueError as error:
        sys.exit(str(error))
    # The owner may replace the official take while Whisper loads. Decode only the verified bytes.
    with TemporaryFile(dir=stage, buffering=0) as recording:
        with Path(inputs["voice"]).open("rb") as source:
            copyfileobj(source, recording)
        recording.seek(0)
        verify_recording(file_digest(recording, "sha256").hexdigest())
        recording.seek(0)
        with wave.open(recording, "rb") as audio:
            duration = round(1000 * audio.getnframes() / audio.getframerate())
        recording.seek(0)
        result = run(
            [str(python), "-I", "--", "transcribe.py"],
            shell=False,
            stdin=recording,
            stdout=PIPE,
            cwd=Path.cwd(),
        )
    if result.returncode:
        sys.exit("Vietnamese transcription failed. Check the local Whisper runtime and checkpoint.")
    heard = word_times(result.stdout, duration)
    anchors, speech = align(words, heard)
    # A preview needs real anchors across the take. Flag short interpolations for human inspection.
    starts: list[int] = []
    previous = -1
    unmatched = 0
    for index in range(len(words)):
        unmatched = 0 if index in anchors else unmatched + 1
        if unmatched > 3:
            sys.exit("Cannot align narration: check the recording against G2 and the Whisper word times.")
    for index in range(len(words) + 1):
        if index == len(words):
            start = duration
        elif index in speech:
            start = speech[index].start_ms
        else:
            continue
        left = starts[-1] if starts else 0
        for offset in range(1, index - previous):
            starts.append(left + round((start - left) * offset / (index - previous)))
        starts.append(start)
        previous = index
    if len(anchors) < 3:
        sys.exit("Cannot align three preview beats to the approved narration.")

    # Split at sentence boundaries or a full two-line mobile caption, whichever comes first.
    groups: list[tuple[int, int]] = []
    begin = 0
    for i, word in enumerate(words):
        if len(word) > 24:
            sys.exit(f"Caption word too wide for the preview: {word}")
        lines = caption_lines(words[begin : i + 1])
        if len(lines) > 2 or i - begin == 12:
            # Keep the next clause together, especially a negation in the payoff.
            end = next(
                (j for j in range(i, begin, -1) if words[j - 1].endswith((",", ";", ":"))),
                i,
            )
            if len(caption_lines(words[end : i + 1])) > 2:
                end = i
            if end == i and word.endswith(("?", "!", ".")) and i - begin >= 5:
                if len(caption_lines(words[i - 2 : i + 1])) <= 2:
                    end = i - 2
            groups.append((begin, end))
            begin = end
        if word.endswith(("?", "!", ".")) or i + 1 == len(words):
            groups.append((begin, i + 1))
            begin = i + 1
    while len(groups) < 3:
        first, last = max(groups, key=lambda pair: pair[1] - pair[0])
        mid = (first + last) // 2
        pos = groups.index((first, last))
        groups[pos : pos + 1] = [(first, mid), (mid, last)]

    bounds = []
    for number, (first, last) in enumerate(groups, start=1):
        indices = range(first, last)
        if anchors.isdisjoint(indices):
            sys.exit(f"Cannot align caption {number} to the recording.")
        # Interpolation can fill a scene, but it is not evidence of speech in a pause.
        spans = [
            span
            for i in indices
            if (span := speech.get(i)) and span.end_word <= last and span.start_ms < span.end_ms
        ]
        if not spans:
            sys.exit(f"Cannot align caption {number}: check speech times against the recording.")
        bounds.append((spans[0].start_ms, max(span.end_ms for span in spans)))

    # An estimated onset can fall inside the preceding caption's known speech.
    # Move the shared scene cut only when both sides can keep their full interval.
    for i in range(1, len(groups)):
        cut = groups[i][0]
        previous_end, next_start = bounds[i - 1][1], bounds[i][0]
        if previous_end <= next_start:
            starts[cut] = min(next_start, max(previous_end, starts[cut]))

    scenes = []
    cues = []
    beats = {}
    selected = {1: "hook", (len(groups) + 1) // 2: "mechanism", len(groups): "payoff"}
    for number, (first, last) in enumerate(groups, start=1):
        start, end = starts[first], starts[last]
        onset, offset = bounds[number - 1]
        cue_start = max(start, onset)
        cue_end = min(end, offset)
        if cue_end <= cue_start:
            sys.exit(f"Cannot align caption {number}: check speech times against the recording.")
        caption = "\n".join(caption_lines(words[first:last]))
        cues.append(f"{number}\n{timestamp(cue_start)} --> {timestamp(cue_end)}\n{caption}\n")
        data = {"start_ms": start if first else 0, "end_ms": end, "caption": caption}
        scenes.append({"id": f"scene-{number:03}", "data": data})
        if number in selected:
            beats[selected[number]] = caption

    (stage / "captions.srt").write_text("\n".join(cues), encoding="utf-8")
    alignment = {"heard_ms": heard, "estimated_words": [i + 1 for i in range(len(words)) if i not in anchors]}
    for name, value in (("alignment", alignment), ("scenes", scenes), ("beats", beats)):
        contents = json.dumps(value, ensure_ascii=False, indent=2)
        (stage / f"{name}.json").write_text(contents + "\n", encoding="utf-8")


if __name__ == "__main__":
    plan()
