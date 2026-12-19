import json
import os
import shutil
import subprocess
import sys
import wave
from hashlib import sha256
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts"
pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="real FFmpeg media fixtures"
)


@pytest.fixture
def audio_quality(monkeypatch):
    monkeypatch.syspath_prepend(str(PACK))
    import final_audio

    return final_audio


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True)


def mp4(final: Path, seconds: int, *args: str) -> None:
    ffmpeg("-f", "lavfi", "-i", f"color=d={seconds}:s=32x32", *args, "-c:v", "mpeg4", str(final))


def test_normalize_and_decode_aac_roundtrip(tmp_path, monkeypatch, audio_quality):
    voice, normalized, final, decoded = (
        tmp_path / name for name in ("voice.wav", "n.wav", "final.mp4", "d.wav")
    )
    ffmpeg("-f", "lavfi", "-i", "sine=d=2:r=44100", str(voice))
    monkeypatch.setenv(
        "REEL_PARAMS", json.dumps({"recording_sha256": sha256(voice.read_bytes()).hexdigest()})
    )
    audio_quality.normalize_voice(voice, normalized)
    mp4(final, 2, "-i", str(normalized), "-c:a", "aac")
    assert audio_quality.decode_final(final, decoded) == 2000
    with wave.open(str(decoded)) as pcm:
        assert (pcm.getframerate(), pcm.getnframes()) == (48000, 96000)
    ffmpeg("-y", "-f", "lavfi", "-i", "sine=f=500:d=2", str(voice))
    with pytest.raises(SystemExit, match="SHA-256 mismatch"):
        audio_quality.normalize_voice(voice, normalized)


@pytest.mark.parametrize(
    ("frame_condition", "reason"),
    [
        ("lt(n,36000)", "Leading"),
        ("gte(n,108000)", "Trailing"),
        ("between(n,36000,107999)", "Internal"),
        ("lt(n,35999)", None),
        ("gte(n,108001)", None),
        ("between(n,36000,107998)", None),
        ("1", "No audible audio"),
    ],
)
def test_pcm_silence_limits_are_inclusive(tmp_path, audio_quality, frame_condition, reason):
    final, wav = tmp_path / "final.mp4", tmp_path / "decoded.wav"
    # ALAC preserves the exact sample at either end of the nominal silence interval.
    audio = f"aevalsrc='if({frame_condition},0,0.37*cos(2*PI*1000*t))':d=3:s=48000"
    mp4(final, 3, "-f", "lavfi", "-i", audio, "-c:a", "alac")
    if reason is None:
        assert audio_quality.decode_final(final, wav) == 3000
    else:
        with pytest.raises(ValueError, match=reason):
            audio_quality.decode_final(final, wav)


@pytest.mark.parametrize(
    ("delay", "duration", "audio_filter", "reason"),
    [
        ("1", "3", "volume=2.8", "Leading"),
        ("0", "1", "volume=2.8", "Trailing"),
        ("0", "1.3", "asetpts='PTS+(1.7/TB)*gte(N,24000)',volume=2.8", "Internal"),
    ],
)
def test_mp4_presentation_gaps(tmp_path, audio_quality, delay, duration, audio_filter, reason):
    final = tmp_path / "final.mp4"
    # Ubuntu FFmpeg 8.0.1 can keep all frames with aselect. End the tone early
    # for the tail gap and shift the packet clock by 1.7 seconds for the middle gap.
    tone = ["-itsoffset", delay, "-f", "lavfi", "-i", f"sine=d={duration}:r=48000"]
    mp4(final, 3, *tone, "-af", audio_filter, "-c:a", "aac")
    with pytest.raises(ValueError, match=reason):
        audio_quality.decode_final(final, tmp_path / "decoded.wav")


def test_final_requires_video(tmp_path, audio_quality):
    final = tmp_path / "audio-only.mp4"
    ffmpeg("-f", "lavfi", "-i", "sine=d=2,volume=2.8", "-c:a", "aac", str(final))
    with pytest.raises(ValueError, match="video"):
        audio_quality.decode_final(final, tmp_path / "decoded.wav")


def test_check_command_distinguishes_rejection_from_tool_failure(tmp_path: Path) -> None:
    final = tmp_path / "final.mp4"
    mp4(final, 2, "-f", "lavfi", "-i", "sine=d=2,volume=2.8", "-c:a", "aac")
    command = [sys.executable, "-B", str(PACK / "final_audio.py")]
    env = {"REEL_ARTIFACT": str(final), "PATH": os.environ["PATH"]}
    passed = subprocess.run(command, env=env, capture_output=True, check=False)
    assert passed.returncode == 0
    assert b"LUFS" in passed.stdout
    assert b"dBTP" in passed.stdout
    failed = subprocess.run(command, env=env | {"PATH": ""}, capture_output=True, check=False)
    assert (failed.returncode, b"Cannot run ffprobe" in failed.stderr) == (2, True)
    probe = tmp_path / "ffprobe"
    probe.write_text("#!/bin/sh\necho '{}'\n")
    probe.chmod(0o755)
    malformed = subprocess.run(command, env=env | {"PATH": str(tmp_path)}, capture_output=True, check=False)
    assert (malformed.returncode, b"FFprobe" in malformed.stderr) == (2, True)
    original = final.read_bytes()
    edit = original.rindex(b"elst")
    final.write_bytes(original[: edit + 8] + b"\0\0\0\3" + original[edit + 12 :])
    unsupported = subprocess.run(command, env=env, capture_output=True, check=False)
    assert (unsupported.returncode, b"edit list" in unsupported.stderr) == (1, True)
    payload = original.index(b"mdat") + 4
    end = original.index(b"moov") - 4
    final.write_bytes(original[:payload] + bytes(end - payload) + original[end:])
    corrupt = subprocess.run(command, env=env, capture_output=True, check=False)
    assert (corrupt.returncode, b"Invalid MP4 audio" in corrupt.stderr) == (1, True)
    final.write_bytes(original.replace(b"url \0\0\0\1", b"url \0\0\0\0"))
    rejected = subprocess.run(command, env=env, capture_output=True, check=False)
    assert (rejected.returncode, b"data references" in rejected.stderr) == (1, True)


def test_check_rejects_picture_gap_even_with_full_track_duration(tmp_path):
    final = tmp_path / "gap.mp4"
    mp4(
        final,
        6,
        "-f",
        "lavfi",
        "-i",
        "sine=d=6:r=48000,volume=9.5dB",
        "-vf",
        r"select=not(between(n\,25\,74))",
        "-fps_mode",
        "passthrough",
        "-c:a",
        "aac",
    )
    result = subprocess.run(
        [sys.executable, "-B", str(PACK / "final_audio.py")],
        env={"PATH": os.environ["PATH"], "REEL_ARTIFACT": str(final)},
        capture_output=True,
        check=False,
    )
    # The first and last frame stay in place; only timestamps between them expose the gap.
    assert result.returncode == 1
    assert b"Picture coverage has a gap" in result.stderr


def test_check_rejects_ambiguous_picture_tracks(tmp_path):
    final = tmp_path / "two-tracks.mp4"
    mp4(
        final,
        3,
        "-f",
        "lavfi",
        "-i",
        "color=d=1:s=32x32",
        "-f",
        "lavfi",
        "-i",
        "sine=d=3:r=48000,volume=9.5dB",
        "-map",
        "0:v",
        "-map",
        "1:v",
        "-map",
        "2:a",
        "-disposition:v:0",
        "0",
        "-disposition:v:1",
        "default",
        "-c:a",
        "aac",
    )
    result = subprocess.run(
        [sys.executable, "-B", str(PACK / "final_audio.py")],
        env={"PATH": os.environ["PATH"], "REEL_ARTIFACT": str(final)},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert b"exactly one MP4 video track" in result.stderr


@pytest.mark.parametrize(
    ("output", "error", "probe_status", "status", "diagnostic"),
    [
        ("{}", "", 0, 2, b"FFprobe"),
        (
            '{"streams":[{"time_base":"1/25","r_frame_rate":"25/1","start_pts":0,"duration_ts":50}],'
            '"frames":[{"pts":false,"duration":1}]}',
            "",
            0,
            2,
            b"FFprobe",
        ),
        ("", "Invalid data found when processing input", 1, 1, b"Invalid MP4 picture"),
        (None, "Error while decoding stream #0:0", 0, 1, b"Invalid MP4 picture"),
        (None, "Unexpected probe failure", 0, 2, b"ffprobe reported errors"),
    ],
)
def test_check_classifies_picture_probe_failures(tmp_path, output, error, probe_status, status, diagnostic):
    final = tmp_path / "valid.mp4"
    mp4(final, 2, "-f", "lavfi", "-i", "sine=d=2:r=48000,volume=9.5dB", "-c:a", "aac")
    ffprobe = shutil.which("ffprobe")
    probe = tmp_path / "ffprobe"
    probe.write_text(
        f"""#!{sys.executable}
import os, subprocess, sys
args = [{ffprobe!r}, *sys.argv[1:]]
if '-show_frames' in sys.argv:
    output = {output!r}
    if output is None:
        subprocess.run(args, check=True)
    else:
        print(output)
    if {error!r}:
        print({error!r}, file=sys.stderr)
    sys.exit({probe_status})
else:
    os.execv(args[0], args)
"""
    )
    probe.chmod(0o755)
    result = subprocess.run(
        [sys.executable, "-B", str(PACK / "final_audio.py")],
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "REEL_ARTIFACT": str(final)},
        capture_output=True,
        check=False,
    )
    assert result.returncode == status
    assert diagnostic in result.stderr


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        ("0.3*cos(2*PI*1000*t)", "LUFS"),
        ("0.5*cos(2*PI*1000*t)", "LUFS"),
        ("if(eq(n,24000),0.99,0.35*cos(2*PI*1000*t))", "dBTP"),
        ("if(eq(n,24000),pow(10,-0.997/20),0.35*cos(2*PI*1000*t))", "dBTP"),
        ("if(eq(n,24000),pow(10,-1.003/20),0.35*cos(2*PI*1000*t))", None),
    ],
)
def test_measured_loudness_and_true_peak(tmp_path, audio_quality, expression, reason):
    final = tmp_path / "final.mp4"
    mp4(final, 2, "-f", "lavfi", "-i", f"aevalsrc='{expression}':d=2:s=48000", "-c:a", "alac")
    if reason is None:
        assert audio_quality.decode_final(final, tmp_path / "decoded.wav") == 2000
        return
    with pytest.raises(ValueError, match=reason):
        audio_quality.decode_final(final, tmp_path / "decoded.wav")
