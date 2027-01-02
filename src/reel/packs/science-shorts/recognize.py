"""Read decoded WAV from stdin and report the local model's Vietnamese word evidence."""

import json
import os
import sys
from hashlib import file_digest
from importlib.metadata import distributions, version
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
            self,
            audio: BinaryIO,
            *,
            language: str,
            word_timestamps: bool,
            condition_on_previous_text: bool,
            temperature: float,
        ) -> tuple[Iterator[Segment], object]: ...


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
        print(json.dumps([sys.version, sorted((dist.name, dist.version) for dist in distributions())]))
        return 0
    if not TYPE_CHECKING:
        from faster_whisper import WhisperModel

    model = WhisperModel(str(checkpoint), device="cpu", compute_type="int8", local_files_only=True)
    segments, _ = model.transcribe(
        sys.stdin.buffer,
        language="vi",
        word_timestamps=True,
        condition_on_previous_text=False,
        temperature=0.0,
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
