"""Check the Short's pinned model and fingerprint the runtime used to run it."""

import csv
import json
import sys
from hashlib import file_digest, sha256
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
from runpy import run_path

# The offline model, audio decoder, VAD, tokenizer and their array backend.
# Wheel inventories include companion native libraries (e.g. av.libs).
RUNTIME_PACKAGES = (
    "av",
    "ctranslate2",
    "faster-whisper",
    "huggingface-hub",
    "numpy",
    "onnxruntime",
    "tokenizers",
)


def runtime_digest() -> str:
    runtime = []
    for name in RUNTIME_PACKAGES:
        dist = distribution(name)
        module = name.replace("-", "_")
        spec = find_spec(module)
        # Distribution.files silently omits missing paths on supported Python
        # versions. Read the wheel inventory so disappearance fails closed.
        record = dist.read_text("RECORD")
        if not record or spec is None or spec.origin is None:
            raise ValueError(f"Cannot identify the installed recognition runtime: {name}.")
        origin = Path(spec.origin).resolve()
        files = {}
        origins = set()
        roots = {module, f"{module}.libs", f"{module}.dylibs"}
        for filename, _, _ in csv.reader(record.splitlines()):
            entry = Path(filename)
            if not entry.parts or entry.parts[0] not in roots or "__pycache__" in entry.parts:
                continue
            if ".." in entry.parts:
                raise ValueError(f"Invalid recognition wheel path: {filename}.")
            path = dist.locate_file(filename)
            if not isinstance(path, Path):
                raise ValueError(f"Expected a filesystem installation of {name}.")
            if not path.is_file():
                raise ValueError(f"Missing recognition runtime file: {path}.")
            with path.open("rb") as stream:
                files[entry.as_posix()] = file_digest(stream, "sha256").hexdigest()
            if path.name == "__init__.py":
                origins.add(path.resolve())
        if origin not in origins:
            raise ValueError(f"Cannot identify the loaded recognition package: {name}.")
        runtime.append((name, dist.version, files))
    return sha256(json.dumps([sys.version, runtime], sort_keys=True).encode()).hexdigest()


if __name__ == "__main__":
    sys.argv[1:] = ["--check"]
    try:
        run_path("recognize.py", run_name="__main__")
    except SystemExit as result:
        if result.code != 0:
            raise
    print(runtime_digest())
