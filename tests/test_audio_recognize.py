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


def recognize(pack: Path, sample: int, *args: str) -> CompletedProcess[bytes]:
    return recognize_pcm(pack, [(250, sample)], *args)


def recognize_pcm(pack: Path, spans: list[tuple[int, int]], *args: str) -> CompletedProcess[bytes]:
    pcm = io.BytesIO()
    with wave.open(pcm, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        for milliseconds, sample in spans:
            wav.writeframesraw(sample.to_bytes(2, "little") * (16 * milliseconds))
    return run(
        [str(pack / "runtime/bin/python"), "-I", "-B", "--", "recognize.py", *args],
        cwd=pack,
        env={**os.environ, "REEL_WHISPER_HOME": str(pack), "HF_HUB_OFFLINE": "0"},
        input=pcm.getvalue(),
        capture_output=True,
        shell=False,
        timeout=5,
    )


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
@pytest.mark.parametrize("mode", ["short", "short-silent-edge", "long"])
def test_final_verifies_audio_in_its_recognition_mode(
    runtime: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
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
               '-f', 'f32le', 'pipe:1'], input=audio.read(), capture_output=True,
              check=True, shell=False).stdout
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

    def transcribe(self, audio, *, language, word_timestamps, condition_on_previous_text, temperature):
        assert language == 'vi' and word_timestamps and not condition_on_previous_text
        assert temperature == 0.0
        if hasattr(audio, 'read'):
            audio = decode_audio(audio, sampling_rate=16000)
        # Over long context the model loses the second phrase. In short context
        # infer its word from the actual post-AAC signal, not the expected text.
        audible = next(i for i, sample in enumerate(audio) if abs(sample) >= 0.05)
        first_second = audio[audible:audible+16000]
        hz = sum(a < 0 <= b for a, b in zip(first_second, first_second[1:]))
        text = 'ảo' if hz > 950 else 'rain' if hz > 660 else 'mưa'
        words = [SimpleNamespace(word=text, start=audible/16000,
                                 end=(audible+16000)/16000, probability=0.9)]
        if len(audio) > 13*16000:
            # This particular second phrase is intelligible only with its long context.
            last_second = audio[-24000:-8000]
            if sum(a < 0 <= b for a, b in zip(last_second, last_second[1:])) > 950:
                words.append(SimpleNamespace(word='tạnh', start=12.1, end=13.1, probability=0.9))
        return iter([SimpleNamespace(id=1, start=words[0].start, words=words,
                                     text=' '.join(word.word for word in words))]), None
"""
        )
    monkeypatch.setenv("REEL_WHISPER_HOME", str(pack))
    monkeypatch.setenv("REEL_STAGING", str(tmp_path))
    script = tmp_path / "script.md"
    short = mode != "long"
    narration = "mưa (rain)." if short else "mưa tạnh."
    script.write_text(f"## Narration\n{narration} [C1]\n\n## Sources\n- [C1] Synthetic fixture.\n")
    duration = {"short": 8.5, "short-silent-edge": 12.6, "long": 13.6}[mode]
    first = r"between(t\,0.5\,4.3)*sin(2*PI*440*t)"
    second = rf"+between(t\,5.5\,{duration - 0.5})*sin(2*PI*{880 if short else 1100}*t)"
    final = tmp_path / "final.mp4"
    run(
        [
            *f"ffmpeg -v error -f lavfi -i color=s=32x32:r=30:d={duration} -f lavfi -i".split(),
            f"aevalsrc=0.25*({first}{second}):s=48000:d={duration}",
            *"-af loudnorm=I=-12:TP=-2 -ar 48000 -c:v mpeg4 -c:a aac".split(),
            str(final),
        ],
        check=True,
        shell=False,
    )

    verify_final(final, script, short=short)


@pytest.fixture
def speech_runtime(runtime: tuple[Path, Path]) -> Path:
    """Use PCM levels as deterministic speech markers at the model boundary."""
    pack, site = runtime
    whisper = site / "faster_whisper"
    (whisper / "audio.py").write_text(
        """\
from array import array
import wave

def decode_audio(audio, *, sampling_rate):
    with wave.open(audio, 'rb') as wav:
        assert wav.getframerate() == sampling_rate
        return array('f', (value / 32768 for value in array('h', wav.readframes(wav.getnframes()))))
"""
    )
    with (whisper / "__init__.py").open("a") as stub:
        stub.write(
            """\

from itertools import groupby
from .audio import decode_audio

class WhisperModel:
    def __init__(self, *args, **kwargs):
        pass

    def transcribe(self, audio, *, language, word_timestamps, condition_on_previous_text, temperature):
        assert language == 'vi' and word_timestamps and not condition_on_previous_text
        assert temperature == 0.0
        pcm = decode_audio(audio, sampling_rate=16000) if hasattr(audio, 'read') else audio
        words = []
        start = 0
        for level, frames in groupby(pcm, key=lambda sample: round(sample * 32768)):
            end = start + sum(1 for _ in frames)
            word = {8000: 'mưa', 9000: 'tạnh', 400: 'thêm', 600: 'lạ',
                    10001: 'trước', 10002: 'sau', 10003: 'lỗi'}.get(level)
            if word and end-start >= 3200 and not (level == 600 and len(pcm) < 120000):
                left, right = start/16000, end/16000
                if len(pcm) < 120000:
                    if level == 10001: left = -0.02
                    if level == 10002: right = len(pcm)/16000 + 0.02
                words.append(SimpleNamespace(word=word, start=left, end=right, probability=0.9))
            start = end
        if not words:
            words.append(SimpleNamespace(word='ảo', start=0.02, end=0.1, probability=0.9))
        text = ' '.join(word.word for word in words)
        if 'lỗi' in text and len(pcm) < 120000:
            text += ' thiếu'
        return iter([SimpleNamespace(id=1, start=words[0].start, words=words, text=text)]), None
"""
        )
    return pack


def test_short_keeps_neighboring_pauses_from_isolating_a_click(speech_runtime: Path) -> None:
    spans = [(300, 0), (6960, 8000), (220, 0), (40, 11000), (240, 0), (6000, 9000), (300, 0)]
    result = recognize_pcm(speech_runtime, spans, "--short")
    assert result.returncode == 0, result.stderr
    assert [row[0] for row in json.loads(result.stdout)] == ["mưa", "tạnh"]


def test_short_preserves_soft_speech_at_a_would_be_cut(
    speech_runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(PACK))
    from final_speech import verify_words

    spans = [(400, 0), (4440, 8000), (320, 400), (600, 8000), (460, 0), (3200, 9000)]
    result = recognize_pcm(speech_runtime, spans, "--short")
    assert result.returncode == 0, result.stderr
    script = "## Narration\nmưa mưa tạnh. [C1]\n\n## Sources\n- [C1] Synthetic fixture.\n"
    with pytest.raises(ValueError, match="heard 'thêm' at word 2"):
        verify_words(script, result.stdout.decode(), 9420)


def test_short_rejects_unaccounted_soft_activity_at_a_pause(speech_runtime: Path) -> None:
    spans = [(400, 0), (4000, 8000), (100, 0), (300, 700), (400, 0), (3500, 9000), (300, 0)]
    result = recognize_pcm(speech_runtime, spans, "--short")
    assert (result.returncode, result.stdout) == (1, b"")
    assert b"Unaccounted audio at 4.500s" in result.stderr


def test_short_rejects_a_word_lost_by_windowed_recognition(speech_runtime: Path) -> None:
    spans = [(400, 0), (3900, 8000), (320, 600), (740, 0), (3500, 9000), (300, 0)]
    result = recognize_pcm(speech_runtime, spans, "--short")
    assert (result.returncode, result.stdout) == (1, b"")
    assert "lạ" in result.stderr.decode()


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        (10002, 9000, b"outside its window"),
        (8000, 10001, b"outside its window"),
        (8000, 10003, b"segment 1 at 5.500s"),
    ],
)
def test_short_rejects_unverifiable_window_without_partial_evidence(
    speech_runtime: Path, first: int, second: int, message: bytes
) -> None:
    spans = [(500, 0), (3800, first), (1200, 0), (2500, second), (300, 0)]
    result = recognize_pcm(speech_runtime, spans, "--short")
    assert (result.returncode, result.stdout) == (1, b"")
    assert message in result.stderr


def test_runner_rejects_unknown_mode(runtime: tuple[Path, Path]) -> None:
    result = recognize(runtime[0], 49, "--shrot")
    assert (result.returncode, result.stdout) == (2, b"")
    assert b"--shrot" in result.stderr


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
