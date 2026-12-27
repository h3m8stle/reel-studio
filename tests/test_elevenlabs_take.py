import http.client
import json
import os
import runpy
import sys
import wave
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from subprocess import PIPE, Popen, run
from tempfile import TemporaryDirectory

import pytest
from click.testing import CliRunner
from test_science_shorts import NARRATION, SCRIPT, make_short

from reel.cli import main
from reel.video import show_gate


class SpeechTransport:
    def __init__(self, body):
        self.body = body
        self.status = 200
        self.length = None
        self.calls = []
        self.on_request = lambda: None

    def connect(self, host, *, timeout):
        transport = self

        class Connection:
            def request(self, method, url, *, body, headers):
                transport.calls.append((host, method, url, json.loads(body), headers))
                transport.on_request()

            def getresponse(self):
                response = BytesIO(transport.body)
                response.status = transport.status
                response.length = transport.length
                return response

            def close(self):
                pass

        return Connection()


def mp3(seconds):
    with TemporaryDirectory() as directory:
        # A seekable output includes the encoder delay/padding metadata needed at exact duration limits.
        run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=44100:cl=mono",
                "-t",
                str(seconds),
                "-b:a",
                "128k",
                "fixture.mp3",
            ],
            cwd=directory,
            check=True,
            capture_output=True,
        )
        return Path(directory, "fixture.mp3").read_bytes()


@pytest.fixture
def scenario(channel, tmp_path, monkeypatch, request):
    profile = getattr(request, "param", "short")
    runner, adapter = make_short(channel, tmp_path, monkeypatch, legacy=False, video_format=profile)
    adapter.script = SCRIPT.replace("A cold glass can collect water from the air.", NARRATION)
    result = runner.invoke(main, ["tick", "cold-glass"])
    assert result.exit_code == 0, result.output
    gate = show_gate(channel, "cold-glass", "g2")
    assert gate.status == "waiting"
    assert gate.revision
    pack = channel / "packs/science-shorts"
    monkeypatch.syspath_prepend(str(pack))
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    monkeypatch.setenv("REEL_RECORDINGS", str(recordings))
    monkeypatch.setenv("ELEVENLABS_API_KEY", "fixture-key-not-for-logging")
    return runner, adapter, pack, recordings, gate.revision


def approve(runner, revision):
    result = runner.invoke(main, ["approve", "cold-glass", "g2", revision])
    assert result.exit_code == 0, result.output


def take(pack, revision, *, voice="fixtureVoice", model="fixture_model"):
    command = runpy.run_path(str(pack / "elevenlabs_take.py"))["main"]
    return CliRunner().invoke(
        command,
        ["cold-glass", "--revision", revision, "--voice-id", voice, "--model-id", model],
    )


def test_approved_narration_makes_a_reusable_take(scenario, monkeypatch, tmp_path):
    runner, _, pack, recordings, revision = scenario
    approve(runner, revision)
    transport = SpeechTransport(mp3(2))
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)

    video = pack.parents[1] / "videos/cold-glass"
    state, settings = video / "state.json", video / "video.yaml"
    before = state.read_bytes(), settings.read_bytes()
    result = take(pack, revision)
    assert result.exit_code == 0, result.output
    assert (state.read_bytes(), settings.read_bytes()) == before
    label, digest = result.output.strip().split(": ")
    assert label == "recording_sha256"
    wav = recordings / f"{digest}.wav"
    assert sha256(wav.read_bytes()).hexdigest() == digest
    with wave.open(str(wav), "rb") as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 48000)
        assert 1.9 < audio.getnframes() / audio.getframerate() < 2.1
    assert len(transport.calls) == 1
    host, method, url, payload, headers = transport.calls[0]
    assert (host, method, url) == (
        "api.elevenlabs.io",
        "POST",
        "/v1/text-to-speech/fixtureVoice?output_format=mp3_44100_128",
    )
    assert payload == {"text": NARRATION, "model_id": "fixture_model"}
    assert headers["xi-api-key"] == "fixture-key-not-for-logging"
    assert headers["Content-Type"] == "application/json"

    monkeypatch.delenv("ELEVENLABS_API_KEY")
    reused = take(pack, revision)
    assert reused.exit_code == 0, reused.output
    assert reused.output == result.output
    assert len(transport.calls) == 1

    staging = tmp_path / "voice-stage"
    staging.mkdir()
    voice = run(
        [sys.executable, str(pack / "voice.py")],
        env=os.environ | {"REEL_STAGING": str(staging), "REEL_PARAMS": json.dumps({label: digest})},
        capture_output=True,
        text=True,
        check=False,
    )
    assert voice.returncode == 0, voice.stderr
    assert (staging / "voice.wav").read_bytes() == wav.read_bytes()


@pytest.mark.parametrize(
    "condition", ["unapproved", "wrong-revision", "changed-script", "stale", "unsafe-id"]
)
def test_ineligible_gate_never_posts(scenario, monkeypatch, condition):
    runner, _, pack, recordings, revision = scenario
    video = pack.parents[1] / "videos/cold-glass"
    if condition != "unapproved":
        approve(runner, revision)
    voice = "fixtureVoice"
    match condition:
        case "wrong-revision":
            revision = "0" * 64
        case "changed-script":
            script = video / "artifacts/script/script.md"
            script.write_text(script.read_text().replace(NARRATION, "Different narration."))
        case "stale":
            (video / "brief.md").write_text("A new topic replaces the reviewed brief.\n")
        case "unsafe-id":
            voice = "../other?voice"

    transport = SpeechTransport(b"")
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)
    result = take(pack, revision, voice=voice)

    assert result.exit_code != 0
    expected = "IDs must contain" if condition == "unsafe-id" else "G2 is not currently approved"
    assert expected in result.output
    assert not transport.calls
    assert not list(recordings.glob("*.wav"))


def test_gate_change_during_request_does_not_publish(scenario, monkeypatch):
    runner, _, pack, recordings, revision = scenario
    approve(runner, revision)
    script = pack.parents[1] / "videos/cold-glass/artifacts/script/script.md"
    approved = script.read_bytes()
    transport = SpeechTransport(mp3(2))
    transport.on_request = lambda: script.write_text("A different script.")
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)

    result = take(pack, revision)
    assert result.exit_code != 0
    assert "G2 is not currently approved" in result.output
    assert not list(recordings.glob("*.wav"))

    script.write_bytes(approved)
    transport.on_request = lambda: None
    recovered = take(pack, revision)
    assert recovered.exit_code == 0, recovered.output
    assert len(transport.calls) == 2


@pytest.mark.parametrize(
    "failure", ["redirect", "http-error", "transport", "invalid-mp3", "incomplete", "oversize"]
)
def test_provider_failure_is_redacted_not_retried_or_cached(scenario, monkeypatch, failure):
    runner, _, pack, recordings, revision = scenario
    approve(runner, revision)
    manual = recordings / "manual.wav"
    manual.write_bytes(b"existing owned take")
    secret_body = b"fixture-key-not-for-logging and private-response-body"
    transport = SpeechTransport(secret_body)
    match failure:
        case "redirect":
            transport.status = 307
        case "http-error":
            transport.status = 429
        case "transport":

            def disconnect():
                raise http.client.RemoteDisconnected(secret_body.decode())

            transport.on_request = disconnect
        case "incomplete":
            transport.length = len(secret_body) + 1
        case "oversize":
            transport.body = b"x" * (8 * 1024 * 1024 + 1)
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)

    result = take(pack, revision)
    assert result.exit_code != 0
    assert "private-response-body" not in result.output
    assert "fixture-key-not-for-logging" not in result.output
    assert len(transport.calls) == 1
    assert list(recordings.glob("*.wav")) == [manual]
    assert manual.read_bytes() == b"existing owned take"

    transport.status, transport.body, transport.length = 200, mp3(2), None
    transport.on_request = lambda: None
    recovered = take(pack, revision)
    assert recovered.exit_code == 0, recovered.output
    assert len(transport.calls) == 2


@pytest.mark.parametrize("damage", ["missing", "valid-wrong-wav", "corrupt"])
def test_damaged_prior_take_is_not_replaced(scenario, monkeypatch, damage):
    runner, _, pack, recordings, revision = scenario
    approve(runner, revision)
    transport = SpeechTransport(mp3(2))
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)
    first = take(pack, revision)
    assert first.exit_code == 0, first.output
    wav = next(recordings.glob("*.wav"))
    match damage:
        case "missing":
            wav.unlink()
        case "valid-wrong-wav":
            data = wav.read_bytes()
            wav.write_bytes(data[:-2] + bytes([data[-2] ^ 1, data[-1]]))
        case "corrupt":
            wav.write_bytes(b"not a WAV")
    changed = wav.read_bytes() if wav.exists() else None

    result = take(pack, revision)
    assert result.exit_code != 0
    assert "Restore it; no request was sent." in result.output
    assert len(transport.calls) == 1
    assert (wav.read_bytes() if wav.exists() else None) == changed


@pytest.mark.parametrize(
    ("scenario", "seconds", "valid"),
    [
        ("short", 90, True),
        ("short", 91, False),
        ("long", 149, False),
        ("long", 150, True),
        ("long", 209, True),
        ("long", 210, False),
    ],
    indirect=["scenario"],
)
def test_recordings_obey_the_pipeline_duration(scenario, monkeypatch, tmp_path, seconds, valid):
    runner, _, pack, recordings, revision = scenario
    approve(runner, revision)
    transport = SpeechTransport(mp3(seconds))
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)

    result = take(pack, revision)
    assert len(transport.calls) == 1
    if not valid:
        assert result.exit_code != 0
        assert ("150–209 seconds" if seconds >= 149 else "at most 90 seconds") in result.output
        assert not list(recordings.glob("*.wav"))
    else:
        assert result.exit_code == 0, result.output
        label, digest = result.output.strip().split(": ")
        staging = tmp_path / "voice-stage"
        staging.mkdir()
        args = ["--long"] if seconds >= 149 else []
        voice = run(
            [sys.executable, str(pack / "voice.py"), *args],
            env=os.environ | {"REEL_STAGING": str(staging), "REEL_PARAMS": json.dumps({label: digest})},
            capture_output=True,
            text=True,
            check=False,
        )
        assert voice.returncode == 0, voice.stderr
        assert (staging / "voice.wav").read_bytes() == (recordings / f"{digest}.wav").read_bytes()


def test_a_new_g2_voice_or_model_cannot_reuse_stale_audio(scenario, monkeypatch):
    runner, adapter, pack, recordings, revision = scenario
    approve(runner, revision)
    transport = SpeechTransport(mp3(2))
    monkeypatch.setattr(http.client, "HTTPSConnection", transport.connect)
    first = take(pack, revision)
    assert first.exit_code == 0, first.output
    original = next(recordings.glob("*.wav"))
    original_bytes = original.read_bytes()

    transport.body = mp3(3)
    voice = take(pack, revision, voice="anotherVoice")
    assert voice.exit_code == 0, voice.output
    transport.body = mp3(4)
    model = take(pack, revision, model="another_model")
    assert model.exit_code == 0, model.output

    channel = pack.parents[1]
    script = channel / "videos/cold-glass/artifacts/script/script.md"
    adapter.script = script.read_text().replace(NARRATION, "Water in the air can form drops.")
    script.write_text(adapter.script)
    ticked = runner.invoke(main, ["tick", "cold-glass"])
    assert ticked.exit_code == 0, ticked.output
    new_revision = show_gate(channel, "cold-glass", "g2").revision
    assert new_revision
    assert new_revision != revision
    approve(runner, new_revision)
    old = take(pack, revision)
    assert old.exit_code != 0
    transport.body = mp3(5)
    new = take(pack, new_revision)
    assert new.exit_code == 0, new.output
    assert {answer.output for answer in (first, voice, model, new)} == {
        f"recording_sha256: {path.stem}\n" for path in recordings.glob("*.wav")
    }
    assert len({answer.output for answer in (first, voice, model, new)}) == len(transport.calls) == 4
    assert transport.calls[-1][3]["text"] == "Water in the air can form drops."
    assert original.read_bytes() == original_bytes


def test_overlapping_commands_pay_for_one_take(scenario, tmp_path):
    runner, _, pack, recordings, revision = scenario
    approve(runner, revision)
    fixture = tmp_path / "response.mp3"
    fixture.write_bytes(mp3(2))
    requests = tmp_path / "requests"
    client = """
import http.client
import io
import runpy
import sys
import time
from pathlib import Path

class Transport:
    def __init__(self, host, *, timeout):
        pass

    def request(self, method, url, *, body, headers):
        with requests.open("a") as stream:
            stream.write(f"{method} {url}\\n")
        time.sleep(1)

    def getresponse(self):
        response = io.BytesIO(fixture.read_bytes())
        response.status = 200
        response.length = None
        return response

    def close(self):
        pass

script, fixture, requests, *args = sys.argv[1:]
fixture, requests = Path(fixture), Path(requests)
http.client.HTTPSConnection = Transport
sys.path.insert(0, str(Path(script).parent))
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
"""
    command = [
        sys.executable,
        "-c",
        client,
        str(pack / "elevenlabs_take.py"),
        str(fixture),
        str(requests),
        "cold-glass",
        "--revision",
        revision,
        "--voice-id",
        "fixtureVoice",
        "--model-id",
        "fixture_model",
    ]
    with (
        Popen(command, stdout=PIPE, stderr=PIPE, text=True) as first,
        Popen(command, stdout=PIPE, stderr=PIPE, text=True) as second,
    ):
        one, one_error = first.communicate(timeout=15)
        two, two_error = second.communicate(timeout=15)
    assert first.returncode == second.returncode == 0, (one_error, two_error)
    assert one == two
    assert len(requests.read_text().splitlines()) == 1
    assert one == f"recording_sha256: {next(recordings.glob('*.wav')).stem}\n"
