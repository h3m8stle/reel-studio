"""Read decoded WAV from stdin and report local, timed word evidence."""

from __future__ import annotations

import json
import os
import sys
from hashlib import file_digest
from importlib.metadata import version
from itertools import islice, pairwise
from pathlib import Path
from typing import TYPE_CHECKING

# Multilingual faster-whisper-large-v3-turbo. Preview alignment has its own small checkpoint.
REVISION = "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"
FILES = {
    "config.json": "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e",
    "preprocessor_config.json": "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711",
    "tokenizer.json": "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd",
    "vocabulary.json": "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1",
    "model.bin": "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da",
}

RATE = 16_000
FRAME = RATE // 50  # Match Whisper's 20 ms timestamp grid.
CONTEXT = 5 * RATE // 2
type WordEvidence = tuple[str, int, int, float]

if TYPE_CHECKING:
    # The optional runtime is not installed in Reel's environment.
    from collections.abc import Iterator
    from typing import BinaryIO, Protocol

    class Samples(Protocol):
        def __len__(self) -> int: ...
        def __iter__(self) -> Iterator[float]: ...
        def __getitem__(self, index: slice) -> Samples: ...

    def decode_audio(audio: BinaryIO, *, sampling_rate: int) -> Samples: ...

    class Word(Protocol):
        word: str
        start: float
        end: float
        probability: float

    class Segment(Protocol):
        id: int
        start: float
        text: str
        words: list[Word] | None

    class WhisperModel:
        def __init__(self, path: str, *, device: str, compute_type: str, local_files_only: bool) -> None: ...
        def transcribe(
            self,
            audio: BinaryIO | Samples,
            *,
            language: str,
            word_timestamps: bool,
            condition_on_previous_text: bool,
            temperature: float,
        ) -> tuple[Iterator[Segment], object]: ...


class UnverifiableSegmentError(ValueError):
    """The model's word evidence did not account for the segment text."""


def _window_plan(audio: Samples) -> tuple[list[int], list[tuple[int, int]]]:
    """Return contiguous window boundaries and isolated activity beside their cuts."""
    targets = range(5 * RATE, len(audio) - CONTEXT, 5 * RATE)
    if not targets:
        return [0, len(audio)], []

    samples = iter(audio)
    quiet_energy = FRAME * 10 ** (-50 / 10)
    quiet_peak = 10 ** (-42 / 10)
    # Frame ranges of quiet runs, with cumulative active frames at their start.
    pauses: list[tuple[int, int, int]] = []
    quiet_start = active = 0
    frames = len(audio) // FRAME
    for index in range(frames):
        energy = peak = 0.0
        for sample in islice(samples, FRAME):
            power = float(sample) ** 2
            energy += power
            if power > peak:
                peak = power
        if energy > quiet_energy or peak > quiet_peak:
            if index - quiet_start >= 4:
                pauses.append((quiet_start, index, active))
            quiet_start = index + 1
            active += 1
    if frames - quiet_start >= 4:
        pauses.append((quiet_start, frames, active))

    cuts = [0]
    islands: list[tuple[int, int]] = []
    active_at_cut = 0
    candidates = [
        ((start + end) // 2 * FRAME, i, before)
        for i, (start, end, before) in enumerate(pauses)
        if end - start >= 9  # At least 180 ms undisturbed.
    ]
    for target in targets:
        selected = min(
            (
                (cut, i, before)
                for cut, i, before in candidates
                if cut - cuts[-1] >= CONTEXT
                and len(audio) - cut >= CONTEXT
                and abs(cut - target) <= CONTEXT
                # Require 300 ms of activity on each side, not edge silence.
                and before - active_at_cut >= 15
                and active - before >= 15
            ),
            key=lambda entry: abs(entry[0] - target),
            default=None,
        )
        if selected is None:
            continue
        cut, i, active_at_cut = selected
        cuts.append(cut)
        start, end, _ = pauses[i]
        # A brief island between two quiet runs might itself be a soft word.
        if i > 0 and 8 <= start - pauses[i - 1][1] <= 25:
            islands.append((pauses[i - 1][1] * 20, start * 20))
        if i + 1 < len(pauses) and 8 <= pauses[i + 1][0] - end <= 25:
            islands.append((end * 20, pauses[i + 1][0] * 20))
    cuts.append(len(audio))
    return cuts, islands


def _words(
    model: WhisperModel, audio: BinaryIO | Samples, offset: float, *, window_seconds: float | None = None
) -> Iterator[WordEvidence]:
    segments, _ = model.transcribe(
        audio,
        language="vi",
        word_timestamps=True,
        condition_on_previous_text=False,
        temperature=0.0,
    )
    for segment in segments:
        words = segment.words
        if (
            not words
            or any(not word.word.strip() for word in words)
            or segment.text.split() != [part for word in words for part in word.word.split()]
        ):
            raise UnverifiableSegmentError(
                f"Unverifiable Whisper segment {segment.id} at {offset + segment.start:.3f}s."
            )
        for word in words:
            if window_seconds is not None and not 0 <= word.start < word.end <= window_seconds:
                raise UnverifiableSegmentError(
                    f"Whisper word {word.word.strip()!r} has times outside its window at {offset:.3f}s."
                )
            yield (
                word.word.strip(),
                round((offset + word.start) * 1000),
                round((offset + word.end) * 1000),
                word.probability,
            )


def _require_native_evidence(native: Iterator[WordEvidence], windowed: list[WordEvidence]) -> None:
    """Unsplit words must survive in order and overlap their windowed counterparts."""
    cursor = previous_end = 0
    for index, (text, start, end, probability) in enumerate(native, 1):
        if not (previous_end <= start < end and 0.50 <= probability <= 1):
            raise UnverifiableSegmentError(
                f"Uncertain whole-audio word {index}: {text!r} at {start / 1000:.3f}s."
            )
        previous_end = end
        key = text.rstrip(".,?!:;…").lower()
        while cursor < len(windowed) and windowed[cursor][1] < end:
            candidate, _, right, _ = windowed[cursor]
            cursor += 1
            if right > start and key == candidate.rstrip(".,?!:;…").lower():
                break
        else:
            raise UnverifiableSegmentError(
                f"Windowed recognition did not retain whole-audio word {index}: "
                f"{text!r} at {start / 1000:.3f}s."
            )
    if not cursor:
        raise UnverifiableSegmentError("No whole-audio word evidence to corroborate Short recognition.")


def _short_words(model: WhisperModel, audio: Samples) -> list[WordEvidence]:
    cuts, islands = _window_plan(audio)
    if len(cuts) == 2:
        return list(_words(model, audio, 0.0))
    # Nonoverlapping slices cover the entire audio. Use all their words, never
    # splice in the whole-audio decode or consult the approved script.
    rows = [
        row
        for begin, end in pairwise(cuts)
        for row in _words(model, audio[begin:end], begin / RATE, window_seconds=(end - begin) / RATE)
    ]
    for start, end in islands:
        midpoint = (start + end) // 2
        if not any(left <= midpoint < right for _, left, right, _ in rows):
            raise UnverifiableSegmentError(f"Unaccounted audio at {start / 1000:.3f}s beside a Short pause.")
    _require_native_evidence(_words(model, audio, 0.0), rows)
    return rows


def _recognize() -> int:
    args = sys.argv[1:]
    if args not in ([], ["--check"], ["--short"]):
        raise ValueError(f"Unknown recognizer arguments {args!r}; expected --check, --short, or no flags.")
    os.environ["HF_HUB_OFFLINE"] = "1"
    root = Path(os.environ.get("REEL_WHISPER_HOME", ""))
    if not root.is_absolute():
        raise ValueError("Set REEL_WHISPER_HOME to the absolute local Whisper directory.")
    checkpoint = root / REVISION
    if (
        checkpoint.is_symlink()
        or not checkpoint.is_dir()
        or {entry.name for entry in checkpoint.iterdir()} != FILES.keys()
    ):
        raise ValueError(f"Restore exactly the five pinned Turbo checkpoint files in {checkpoint}.")
    for name, digest in FILES.items():
        path = checkpoint / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"Restore the local multilingual checkpoint file {path}.")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Wrong SHA-256 for {path}. Restore the pinned multilingual checkpoint.")

    if version("faster-whisper") != "1.2.1" or version("av") != "16.1.0":
        raise ValueError("Prepare faster-whisper==1.2.1 with av==16.1.0 in the pack runtime.")
    if args == ["--check"]:
        print(f"Verified Turbo checkpoint {REVISION} and runtime versions.")
        return 0
    if not TYPE_CHECKING:
        from faster_whisper import WhisperModel

    model = WhisperModel(str(checkpoint), device="cpu", compute_type="int8", local_files_only=True)
    if args == ["--short"]:
        if not TYPE_CHECKING:
            from faster_whisper.audio import decode_audio

        rows = _short_words(model, decode_audio(sys.stdin.buffer, sampling_rate=RATE))
    else:
        rows = list(_words(model, sys.stdin.buffer, 0.0))
    print(json.dumps(rows, allow_nan=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(_recognize())
    except UnverifiableSegmentError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        print(f"Local Whisper recognition failed: {error}", file=sys.stderr)
        sys.exit(2)
