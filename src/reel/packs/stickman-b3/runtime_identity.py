"""Identify the local render tools without loading Canvas or channel JavaScript."""

import json
import os
import platform
import shutil
import subprocess
from pathlib import Path


def executable(name: str) -> str:
    # Probe, stage and check all start in the pack. Bind PATH before changing child cwd.
    entry = shutil.which(name)
    if entry is None:
        raise FileNotFoundError(f"Cannot find {name} on PATH.")
    path = Path(entry).absolute()
    if path.resolve().is_relative_to(Path.cwd().parent.parent):
        raise ValueError(f"Use a {name} installation outside the channel.")
    return str(path)


def canvas_installation(pack: Path) -> tuple[Path, str]:
    modules = Path(os.environ.get("NODE_PATH", ""))
    if not modules.is_absolute() or os.pathsep in str(modules):
        raise ValueError("Set NODE_PATH to one absolute standalone node_modules directory.")
    package = (modules / "@napi-rs/canvas").resolve(strict=True)
    manifest = (package / "package.json").resolve(strict=True)
    if package.is_relative_to(pack.resolve().parent.parent) or manifest.parent != package:
        raise ValueError("Install Canvas outside the channel.")
    data = json.loads(manifest.read_bytes())
    if not isinstance(data, dict) or data.get("name") != "@napi-rs/canvas":
        raise ValueError("Expected the @napi-rs/canvas manifest.")
    version = data.get("version")
    if not isinstance(version, str):
        raise ValueError("Expected a Canvas version.")
    return package, version


if __name__ == "__main__":
    pack = Path.cwd()
    _, version = canvas_installation(pack)
    node = subprocess.check_output([executable("node"), "--version"], cwd=pack, shell=False, timeout=4)
    ffmpeg = subprocess.check_output([executable("ffmpeg"), "-version"], cwd=pack, shell=False, timeout=4)
    print(
        platform.python_version(),
        platform.system(),
        platform.machine(),
        node.strip(),
        version,
        ffmpeg.splitlines()[0],
    )
