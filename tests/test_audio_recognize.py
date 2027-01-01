import io
import json
import os
import shutil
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
    whisper = site / "faster_whisper"
    whisper.mkdir()
    (whisper / "__init__.py").write_text(RUNTIME)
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


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_short_final_recovers_a_foreign_word_in_a_separate_audio_window(
    runtime: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real check must see both decoded phrases in absolute playback order."""
    monkeypatch.syspath_prepend(str(PACK))
    pack, site = runtime
    check = shutil.copyfile(PACK / "final_speech.py", pack / "final_speech.py")
    verify_final = run_path(str(check))["verify_final"]
    whisper = site / "faster_whisper"
    (whisper / "audio.py").write_text(
        """\
from array import array
from subprocess import run

def decode_audio(audio, *, sampling_rate):
    pcm = run(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-ac', '1', '-ar', str(sampling_rate),
               '-f', 'f32le', 'pipe:1'], input=audio.read(), capture_output=True, check=True).stdout
    return array('f', pcm)
"""
    )
    with (whisper / "__init__.py").open("a") as stub:
        stub.write(
            """\

from .audio import decode_audio

class WhisperModel:
    def __init__(self, *args, **kwargs):
        pass

    def transcribe(self, audio, **kwargs):
        if hasattr(audio, 'read'):
            audio = decode_audio(audio, sampling_rate=16000)
        # Over long context the model loses the second phrase. In short context
        # infer its word from the actual post-AAC signal, not the expected text.
        audible = next(i for i, sample in enumerate(audio) if abs(sample) >= 0.05)
        second = audio[audible:audible+16000]
        hz = sum(a < 0 <= b for a, b in zip(second, second[1:]))
        word = SimpleNamespace(word=' rain' if hz > 660 else ' mưa',
                               start=audible/16000, end=(audible+16000)/16000, probability=0.9)
        return iter([SimpleNamespace(id=1, start=word.start, words=[word], text=word.word)]), None
"""
        )
    monkeypatch.setenv("REEL_WHISPER_HOME", str(pack))
    monkeypatch.setenv("REEL_STAGING", str(tmp_path))
    script = tmp_path / "script.md"
    script.write_text("## Narration\nmưa (rain). [C1]\n\n## Sources\n- [C1] Synthetic fixture.\n")
    final = tmp_path / "final.mp4"
    run(
        [
            *"ffmpeg -v error -f lavfi -i color=s=32x32:r=30:d=8.5 -f lavfi -i".split(),
            "aevalsrc=0.25*(between(t\\,0.5\\,4.3)*sin(2*PI*440*t)"
            "+between(t\\,5.5\\,8)*sin(2*PI*880*t)):s=48000:d=8.5",
            *"-af loudnorm=I=-12:TP=-2 -ar 48000 -c:v mpeg4 -c:a aac".split(),
            str(final),
        ],
        check=True,
        shell=False,
    )

    verify_final(final, script)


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
