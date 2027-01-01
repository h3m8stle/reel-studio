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


def _pause_cuts(audio: Samples) -> list[int]:
    """Cut near a five-second grid, only in the middle of a pause."""
    cuts = [0]
    targets = range(5 * RATE, len(audio) - RATE * 5 // 2, 5 * RATE)
    if targets:
        frame = RATE // 50  # 20 ms
        quiet_energy = frame * 10 ** (-35 / 10)
        samples = iter(audio)
        pauses: list[int] = []
        start = 0
        end = 0
        for end in range(frame, len(audio) + 1, frame):
            if sum(float(sample) ** 2 for sample in islice(samples, frame)) > quiet_energy:
                if end - frame - start >= 5 * frame:
                    pauses.append((start + end - frame) // 2)
                start = end
        if end - start >= 5 * frame:
            pauses.append((start + end) // 2)
        for target in targets:
            cut = min(
                (p for p in pauses if p > cuts[-1] and abs(p - target) <= RATE * 5 // 2),
                key=lambda p: abs(p - target),
                default=None,
            )
            if cut is not None:
                cuts.append(cut)
    cuts.append(len(audio))
    return cuts


def _words(
    model: WhisperModel, audio: BinaryIO | Samples, offset: float
) -> Iterator[tuple[str, int, int, float]]:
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
        yield from (
            (
                word.word.strip(),
                round((offset + word.start) * 1000),
                round((offset + word.end) * 1000),
                word.probability,
            )
            for word in words
        )


def _recognize() -> int:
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
    if sys.argv[1:] == ["--check"]:
        print(f"Verified Turbo checkpoint {REVISION} and runtime versions.")
        return 0
    if not TYPE_CHECKING:
        from faster_whisper import WhisperModel

    model = WhisperModel(str(checkpoint), device="cpu", compute_type="int8", local_files_only=True)
    if sys.argv[1:] == ["--short"]:
        if not TYPE_CHECKING:
            from faster_whisper.audio import decode_audio

        audio = decode_audio(sys.stdin.buffer, sampling_rate=RATE)
        cuts = _pause_cuts(audio)
        # Feed every sample to the model exactly once; keep all words, in window
        # order, with times rebased to the presentation. Never consult G2 here.
        rows = [
            row
            for begin, end in pairwise(cuts)
            for row in _words(model, audio if len(cuts) == 2 else audio[begin:end], begin / RATE)
        ]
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
