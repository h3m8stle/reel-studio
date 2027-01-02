"""Reuse Short recognition from prior promoted evidence, never from a loose cache file."""

import json
import os
import subprocess
from hashlib import file_digest, sha256
from pathlib import Path
from stat import S_ISREG
from time import time_ns
from typing import NamedTuple

from reel.artifacts import open_artifact_nofollow
from reel.channel import ReelError
from reel.video import VideoState

_RECEIPT = Path("artifacts/extract/speech.json")
_LIMIT = 1024 * 1024


class Recognition(NamedTuple):
    key: tuple[str, ...] | None
    rows: str

    def record(self, path: Path) -> None:
        path.write_text(json.dumps({"key": self.key, "rows": self.rows}), encoding="utf-8")


def _prior(video: Path, key: tuple[str, ...]) -> str | None:
    try:
        with os.fdopen(open_artifact_nofollow(video, Path("state.json")), "rb") as stream:
            extract = VideoState.parse(stream.read(), video / "state.json").stages.get("extract")
        expected = extract.artifacts.get("speech-cache") if extract is not None else None
        if expected is None:
            return None
        with os.fdopen(open_artifact_nofollow(video, _RECEIPT), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _LIMIT:
                return None
            raw = stream.read(_LIMIT + 1)
        if sha256(raw).hexdigest() != expected:
            return None
        candidate = json.loads(raw)
        if candidate["key"] == list(key) and isinstance(candidate["rows"], str):
            return candidate["rows"]
    except (OSError, ReelError, ValueError, KeyError, TypeError):
        # Missing, replaced or invalid prior evidence is a cache miss, never a pass.
        pass
    return None


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _identity(raw: bytes) -> tuple[str, str | None]:
    match json.loads(raw):
        case [str(runtime), str(native)]:
            return runtime, native
        case [str(runtime), None]:
            return runtime, None
    raise ValueError("Invalid Short recognition identity.")


def checked_recognition(wav: Path, script: bytes, work: Path) -> Recognition:
    root = Path(os.environ.get("REEL_WHISPER_HOME", ""))
    python = root / "runtime/bin/python"
    if not root.is_absolute() or not python.is_file():
        raise ValueError("Set REEL_WHISPER_HOME to the pinned local Whisper installation.")
    source = Path(__file__).with_name("recognize.py").read_bytes()
    probe = Path(__file__).with_name("short_recognizer_identity.py").read_bytes()
    (work / "recognize.py").write_bytes(source)
    (work / "short_recognizer_identity.py").write_bytes(probe)
    # Run the same sources the probe identified, not an existing site bytecode cache.
    command = [
        str(python),
        "-I",
        "-B",
        "-X",
        f"pycache_prefix={work / 'pycache'}",
        "--",
        "short_recognizer_identity.py",
    ]
    # No inherited loader overrides, package search paths or runtime tuning.
    # Both invocations see the same model, locale and native file clock boundary.
    env = {
        "REEL_WHISPER_HOME": str(root),
        "REEL_NATIVE_STARTED_NS": str(time_ns()),
        "HF_HUB_OFFLINE": "1",
        "LANG": "C.UTF-8",
    }
    contract = subprocess.run(
        command,
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        shell=False,
        check=False,
    )
    if contract.returncode or not contract.stdout:
        raise ValueError("Cannot verify the local Whisper recognition contract. See recognizer error above.")
    identity = _identity(contract.stdout)
    key = None
    if identity[1] is not None:
        # The WAV binds the exact PCM, channels and sample clock, including silence.
        key = (
            "short-speech-v3",
            _digest(wav),
            sha256(script).hexdigest(),
            sha256(source).hexdigest(),
            sha256(probe).hexdigest(),
            str(python),
            str(python.resolve()),
            _digest(python),
            sha256(contract.stdout).hexdigest(),
        )
        if (brief := os.environ.get("REEL_BRIEF")) and (rows := _prior(Path(brief).parent, key)) is not None:
            return Recognition(key, rows)
    with wav.open("rb") as stream:
        result = subprocess.run(
            [*command, "--recognize"],
            cwd=work,
            env=env,
            stdin=stream,
            stdout=subprocess.PIPE,
            shell=False,
            check=False,
        )
    if result.returncode:
        raise ValueError("Cannot verify Vietnamese speech in the final MP4. See recognizer error above.")
    if key is not None:
        try:
            observed = _identity((work / "recognition-identity.json").read_bytes())
        except (OSError, ValueError, RecursionError):
            observed = None
        # Inference can load additional libraries. Never seed a reusable receipt
        # unless the import probe can reproduce the observed native image set.
        if observed != identity:
            key = None
    return Recognition(key, result.stdout.decode("utf-8"))
