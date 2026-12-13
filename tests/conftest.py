from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner

from reel.cli import main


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
