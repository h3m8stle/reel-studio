"""Run only with the pack's separately provisioned faster-whisper interpreter."""

import json
import os
import sys
from hashlib import file_digest
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # The optional runtime is not installed in Reel's environment.
    from collections.abc import Iterator
    from typing import BinaryIO, Protocol

    class Word(Protocol):
        word: str
        start: float
        end: float

    class Segment(Protocol):
        words: list[Word] | None

    class WhisperModel:
        def __init__(self, path: str, *, device: str, compute_type: str, local_files_only: bool) -> None: ...
        def transcribe(
            self, audio: BinaryIO, *, language: str, word_timestamps: bool
        ) -> tuple[Iterator[Segment], object]: ...


# Systran/faster-whisper-small (multilingual). A missing tokenizer can trigger a remote fallback.
REVISION = "536b0662742c02347bc0e980a01041f333bce120"
FILES = {
    "config.json": "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828",
    "tokenizer.json": "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab",
    "vocabulary.txt": "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913",
    "model.bin": "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671",
}


if __name__ == "__main__":
    os.environ["HF_HUB_OFFLINE"] = "1"
    checkpoint = Path(os.environ["REEL_WHISPER_HOME"], REVISION)
    for name, digest in FILES.items():
        path = checkpoint / name
        if not path.is_file() or path.is_symlink():
            sys.exit(f"Restore the local multilingual checkpoint file {path}.")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                sys.exit(f"Wrong SHA-256 for {path}. Restore the pinned multilingual checkpoint.")
    if version("faster-whisper") != "1.2.1" or version("av") != "16.1.0":
        sys.exit("Prepare faster-whisper==1.2.1 with av==16.1.0 in the pack runtime.")
    if not TYPE_CHECKING:
        from faster_whisper import WhisperModel

    model = WhisperModel(str(checkpoint), device="cpu", compute_type="int8", local_files_only=True)
    segments, _ = model.transcribe(sys.stdin.buffer, language="vi", word_timestamps=True)
    print(
        json.dumps(
            [
                [word.word.strip(), round(word.start * 1000), round(word.end * 1000)]
                for segment in segments
                for word in segment.words or []
                if word.word.strip()
            ]
        )
    )
