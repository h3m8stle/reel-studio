"""Identify the installed caption contract without importing pack code during status."""

from hashlib import file_digest
from importlib.util import find_spec
from pathlib import Path


def caption_identity() -> str:
    spec = find_spec("reel.captions")
    if spec is None or not spec.origin:
        raise ValueError("Install reel with caption support in the stage Python environment.")
    with Path(spec.origin).open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


if __name__ == "__main__":
    print(caption_identity(), end="")
