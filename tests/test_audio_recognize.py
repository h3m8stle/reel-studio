import io
import json
import os
import sysconfig
import wave
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from subprocess import CompletedProcess, run
from venv import EnvBuilder

import pytest

PACK = Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts"
PINS = run_path(str(PACK / "recognize.py"))
TURBO = PINS["REVISION"]
RUNTIME = """\
import os
import wave
from pathlib import Path
from types import SimpleNamespace

class WhisperModel:
    def __init__(self, path, *, device, compute_type, local_files_only):
        assert Path(path, 'model.bin').read_bytes() == b'model.bin'
        assert os.environ['HF_HUB_OFFLINE'] == '1' and local_files_only
        assert (device, compute_type) == ('cpu', 'int8')

    def transcribe(self, audio, *, language, word_timestamps, condition_on_previous_text, temperature):
        assert temperature == 0.0
        assert language == 'vi' and word_timestamps and not condition_on_previous_text
        with wave.open(audio, 'rb') as wav:
            sample = int.from_bytes(wav.readframes(1), 'little')
        words = [SimpleNamespace(word=' một', start=0.025, end=0.151, probability=sample / 100),
                 SimpleNamespace(word=' hai', start=0.152, end=0.210, probability=0.50)]
        segments = [SimpleNamespace(id=1, start=0.025, words=words, text=' một hai')]
        if sample in (1, 2):
            segments.append(SimpleNamespace(id=2, start=0.220, words=words if sample == 2 else None,
                                            text=' một thiếu hai'))
        return iter(segments), None
"""


@pytest.fixture
def runtime(tmp_path: Path) -> tuple[Path, Path]:
    # Substitute only file digests so the isolated runner can use tiny local resources.
    runner = PACK / "recognize.py"
    source = runner.read_text()
    checkpoint = tmp_path / TURBO
    checkpoint.mkdir()
    for name, digest in PINS["FILES"].items():
        (checkpoint / name).write_bytes(name.encode())
        source = source.replace(digest, sha256(name.encode()).hexdigest())
    (tmp_path / "recognize.py").write_text(source)
    venv = tmp_path / "runtime"
    EnvBuilder().create(venv)
    site = Path(sysconfig.get_path("purelib", scheme="venv", vars={"base": str(venv)}))
    (site / "faster_whisper.py").write_text(RUNTIME)
    for name, version in [("faster_whisper", "1.2.1"), ("av", "16.1.0")]:
        info = site / f"{name}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
    return tmp_path, site


def recognize(pack: Path, sample: int) -> CompletedProcess[bytes]:
    pcm = io.BytesIO()
    with wave.open(pcm, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(sample.to_bytes(2, "little") * 4000)
    return run(
        [str(pack / "runtime/bin/python"), "-I", "-B", "--", "recognize.py"],
        cwd=pack,
        env={**os.environ, "REEL_WHISPER_HOME": str(pack), "HF_HUB_OFFLINE": "0"},
        input=pcm.getvalue(),
        capture_output=True,
        shell=False,
        timeout=5,
    )


def test_offline_runner_forwards_uncertain_and_boundary_probabilities(runtime: tuple[Path, Path]) -> None:
    pack, _ = runtime
    result = recognize(pack, 49)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [["một", 25, 151, 0.49], ["hai", 152, 210, 0.50]]


@pytest.mark.parametrize("sample", [1, 2])
def test_unverifiable_segment_never_emits_partial_evidence(runtime: tuple[Path, Path], sample: int) -> None:
    result = recognize(runtime[0], sample)
    assert (result.returncode, result.stdout) == (1, b"")
    assert b"segment 2 at 0.220s" in result.stderr


@pytest.mark.parametrize("version_pin", ["av-16.1.0", "faster_whisper-1.2.1", None])
def test_runner_rejects_unpinned_inputs(runtime: tuple[Path, Path], version_pin: str | None) -> None:
    pack, site = runtime
    if version_pin:
        (site / f"{version_pin}.dist-info/METADATA").write_text("Version: 0\n")
    else:
        (pack / TURBO / "model.bin").write_bytes(b"tampered")
    result = recognize(pack, 49)
    assert (result.returncode, result.stdout) == (2, b"")
    assert (b"Prepare faster-whisper==" if version_pin else b"Wrong SHA-256") in result.stderr


@pytest.mark.parametrize("change", ["extra", "missing", "symlink", "hardlink", "directory", "preview"])
def test_runner_requires_only_the_five_pinned_regular_files(runtime, change):
    pack, _ = runtime
    checkpoint = pack / TURBO
    token = checkpoint / "tokenizer.json"
    if change == "extra":
        (checkpoint / "vocabulary.txt").write_text("unverified")
    elif change == "missing":
        token.unlink()
    elif change == "directory":
        checkpoint.rename(pack / "elsewhere")
        checkpoint.symlink_to(pack / "elsewhere")
    elif change == "preview":
        checkpoint.rename(pack / "536b0662742c02347bc0e980a01041f333bce120")
    else:
        original = token.rename(pack / "token")
        if change == "symlink":
            token.symlink_to(original)
        else:
            token.hardlink_to(original)
    result = recognize(pack, 50)
    assert (result.returncode, result.stdout) == (2, b"")
    assert b"checkpoint" in result.stderr
