"""Identify the local render tools without loading Canvas or channel JavaScript."""

import json
import os
import platform
import shutil
import subprocess
from hashlib import file_digest
from pathlib import Path

SYSTEM_CAPTION_FONTS = (
    Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"),
)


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


def caption_font(pack: Path) -> Path | None:
    configured = os.environ.get("REEL_B3_FONT")
    path = Path(configured) if configured else next((p for p in SYSTEM_CAPTION_FONTS if p.is_file()), None)
    if path is None:
        return None
    if not path.is_absolute():
        raise ValueError("Set REEL_B3_FONT to an absolute font file outside the channel.")
    path = path.resolve(strict=True)
    if not path.is_file() or path.is_relative_to(pack.resolve().parent.parent):
        raise ValueError("Use a caption font file outside the channel.")
    if path.suffix.lower() not in {".ttf", ".otf"}:
        raise ValueError("Use a .ttf or .otf caption font file.")
    return path


def _uses_captions() -> bool:
    path = os.environ.get("REEL_BRIEF")
    if not path:
        return False
    try:
        brief = json.loads(Path(path).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        # The renderer owns brief validation and its diagnostics.
        return False
    return isinstance(brief, dict) and bool(brief.get("caption_cues"))


if __name__ == "__main__":
    pack = Path.cwd()
    _, version = canvas_installation(pack)
    font = caption_font(pack) if _uses_captions() else None
    font_identity = None
    if font is not None:
        with font.open("rb") as stream:
            font_identity = (font.name, file_digest(stream, "sha256").hexdigest())
    node = subprocess.check_output([executable("node"), "--version"], cwd=pack, shell=False, timeout=4)
    ffmpeg = subprocess.check_output([executable("ffmpeg"), "-version"], cwd=pack, shell=False, timeout=4)
    # Latin-1 maps each byte to one JSON character without changing ASCII version identities.
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "system": platform.system(),
                "machine": platform.machine(),
                "node": node.strip().decode("latin-1"),
                "canvas": version,
                "ffmpeg": ffmpeg.splitlines()[0].decode("latin-1"),
                "caption_font": font_identity,
            }
        )
    )
