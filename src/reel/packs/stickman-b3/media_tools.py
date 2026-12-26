"""Resolve external tools in the pack before running them in a staging directory."""

import shutil
import subprocess
from pathlib import Path


def executable(name: str) -> str:
    entry = shutil.which(name)
    if entry is None:
        raise FileNotFoundError(f"Cannot find {name} on PATH.")
    path = Path(entry).absolute()
    if path.resolve().is_relative_to(Path.cwd().parent.parent):
        raise ValueError(f"Use a {name} installation outside the channel.")
    return str(path)


def version(name: str) -> str:
    output = subprocess.check_output([executable(name), "-version"], cwd=Path.cwd(), shell=False, timeout=4)
    # Preserve non-UTF-8 version bytes in the JSON identity.
    return output.splitlines()[0].decode("latin-1")
