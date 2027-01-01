import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner

from reel.cli import main


@pytest.fixture(scope="session")
def private_fd_table_available():
    # Probe in a disposable process, never unshare the test runner's FD table.
    if sys.platform != "linux":
        return False
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from ctypes import CDLL, c_uint; "
            "close_range = getattr(CDLL(None), 'close_range', None); "
            # Probe the launcher's exact range; success closes even stdio.
            "os._exit(0 if close_range and close_range(0, c_uint(-1), 2) == 0 else 1)",
        ],
        check=False,
        shell=False,
        timeout=5,
    )
    return probe.returncode == 0


@pytest.fixture(scope="session")
def private_fd_table(private_fd_table_available):
    if not private_fd_table_available:
        pytest.skip("Observer requires libc close_range with CLOSE_RANGE_UNSHARE")


@pytest.fixture(autouse=True)
def isolated_dependency_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("REEL_CACHE_DIR", str(tmp_path / "reel-cache"))


@pytest.fixture
def channel(tmp_path, monkeypatch):
    root = tmp_path / "channel"
    runner = CliRunner()
    result = runner.invoke(main, ["init", "--pack", "demo", str(root)])
    assert result.exit_code == 0, result.output
    monkeypatch.chdir(root)
    contents = (Path(__file__).resolve().parents[1] / "examples/demo-positioning.yaml").read_bytes()
    (root / "g1/positioning.yaml").write_bytes(contents)
    result = runner.invoke(main, ["g1", "approve", sha256(contents).hexdigest(), "--by", "Demo Owner"])
    assert result.exit_code == 0, result.output
    return root
