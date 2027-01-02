"""Exercise native receipt identity without loading fixture code into the process."""

import runpy
import sys
from pathlib import Path
from time import time_ns

import pytest


@pytest.mark.skipif(sys.platform != "darwin", reason="Short receipts use macOS dyld image identities")
def test_short_native_identity_binds_reported_non_system_image(tmp_path, monkeypatch):
    script = (
        Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts/short_recognizer_identity.py"
    )
    digest = runpy.run_path(str(script))["native_digest"]
    library = tmp_path / "native.dylib"
    library.write_bytes(b"same-version original library")
    images = ("/usr/lib/libSystem.B.dylib", str(library))
    monkeypatch.setitem(digest.__globals__, "_dyld_images", lambda: images)

    started = time_ns()
    original = digest(started)
    assert original is not None
    assert digest(started) == original
    library.write_bytes(b"same-version different library")
    assert digest(started) is None  # The path changed after process start.
    changed = digest(time_ns())
    assert changed is not None
    assert changed != original
    library.unlink()
    assert digest(time_ns()) is None
