import io
import json
import os
import sysconfig
import wave
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from subprocess import CompletedProcess, run
from venv import EnvBuilder

import pytest

PACK = Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts"
RUNTIME = """\
import os
import wave
from pathlib import Path
from types import SimpleNamespace

class WhisperModel:
    def __init__(self, path, *, device, compute_type, local_files_only):
        assert Path(path, 'model.bin').read_bytes() == b'tiny'
        assert os.environ['HF_HUB_OFFLINE'] == '1' and local_files_only
        assert (device, compute_type) == ('cpu', 'int8')

    def transcribe(self, audio, *, language, word_timestamps, condition_on_previous_text):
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
    copyfile(PACK / "recognize.py", tmp_path / "recognize.py")
    checkpoint = tmp_path / "revision"
    checkpoint.mkdir()
    (checkpoint / "model.bin").write_bytes(b"tiny")
    (tmp_path / "transcribe.py").write_text(
        f"REVISION = 'revision'\nFILES = {{'model.bin': '{sha256(b'tiny').hexdigest()}'}}\n"
    )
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
        (pack / "revision/model.bin").write_bytes(b"tampered")
    result = recognize(pack, 49)
    assert (result.returncode, result.stdout) == (2, b"")
    assert (b"Prepare faster-whisper==" if version_pin else b"Wrong SHA-256") in result.stderr
