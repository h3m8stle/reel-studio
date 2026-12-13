"""Read decoded WAV from stdin and report the local model's Vietnamese word evidence."""

import json
import os
import sys
from hashlib import file_digest
from importlib.metadata import version
from pathlib import Path
from runpy import run_path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # The optional runtime is not installed in Reel's environment.
    from collections.abc import Iterator
    from typing import BinaryIO, Protocol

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
            self, audio: BinaryIO, *, language: str, word_timestamps: bool, condition_on_previous_text: bool
        ) -> tuple[Iterator[Segment], object]: ...


def _recognize() -> int:
    os.environ["HF_HUB_OFFLINE"] = "1"
    # Use the exact pack sibling without adding the pack or cwd to isolated sys.path.
    source = Path(__file__).resolve().with_name("transcribe.py")
    if source.is_symlink() or not source.is_file():
        raise ValueError("Restore pack sibling transcribe.py with the pinned checkpoint details.")
    pins = run_path(str(source))
    root = Path(os.environ.get("REEL_WHISPER_HOME", ""))
    if not root.is_absolute():
        raise ValueError("Set REEL_WHISPER_HOME to the absolute local Whisper directory.")
    checkpoint: Path = root / pins["REVISION"]
    if checkpoint.is_symlink():
        raise ValueError(f"Restore the local multilingual checkpoint directory {checkpoint}.")
    files: dict[str, str] = pins["FILES"]
    for name, digest in files.items():
        path = checkpoint / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Restore the local multilingual checkpoint file {path}.")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Wrong SHA-256 for {path}. Restore the pinned multilingual checkpoint.")

    if version("faster-whisper") != "1.2.1" or version("av") != "16.1.0":
        raise ValueError("Prepare faster-whisper==1.2.1 with av==16.1.0 in the pack runtime.")
    if not TYPE_CHECKING:
        from faster_whisper import WhisperModel

    model = WhisperModel(str(checkpoint), device="cpu", compute_type="int8", local_files_only=True)
    segments, _ = model.transcribe(
        sys.stdin.buffer, language="vi", word_timestamps=True, condition_on_previous_text=False
    )
    rows: list[tuple[str, int, int, float]] = []
    for segment in segments:
        words = segment.words
        if (
            not words
            or any(not word.word.strip() for word in words)
            or segment.text.split() != [part for word in words for part in word.word.split()]
        ):
            print(f"Unverifiable Whisper segment {segment.id} at {segment.start:.3f}s.", file=sys.stderr)
            return 1
        rows.extend(
            (word.word.strip(), round(word.start * 1000), round(word.end * 1000), word.probability)
            for word in words
        )
    print(json.dumps(rows, allow_nan=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(_recognize())
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        print(f"Local Whisper recognition failed: {error}", file=sys.stderr)
        sys.exit(2)
