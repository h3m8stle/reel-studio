"""Normalize the pinned voice and check the final's audio and picture coverage."""

import json
import math
import os
import struct
import subprocess
import sys
import wave
from array import array
from collections.abc import Iterator
from fractions import Fraction
from hashlib import file_digest
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from audio_snapshot import snapshot
from video_format import VideoFormat, video_format
from voice import verify_recording

RATE = 48_000
SILENCE = int(2**31 * 10 ** (-45 / 20))
NORMALIZE = "loudnorm=I=-12:TP=-2:LRA=11:dual_mono=false"
# Tame speech transients before both passes; never compress the MP4 being checked.
VOICE_FILTER = f"acompressor=threshold=0.25:ratio=3:attack=1:release=100,{NORMALIZE}"
FFMPEG = ["ffmpeg", "-nostdin", "-hide_banner", "-xerror", "-y"]
MOV = ["-f", "mov", "-enable_drefs", "0", "-protocol_whitelist", "file"]


def _run(args: list[str], cwd: Path, *, media: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, shell=False, check=False)
    except OSError as error:
        raise RuntimeError(f"Cannot run {args[0]}: {error}") from error
    detail = result.stderr.strip()
    if result.returncode or (media == "picture" and detail):
        if media and any(
            marker in detail.lower()
            for marker in (
                "invalid data found",
                "error while decoding",
                "error submitting packet to decoder",
                "partial file",
                "moov atom not found",
                "invalid nal unit",
            )
        ):
            raise ValueError(f"Invalid MP4 {media}: {detail}")
        failure = f"failed ({result.returncode})" if result.returncode else "reported errors"
        raise RuntimeError(f"{args[0]} {failure}: {detail}")
    return result


def _measure(source: Path, audio_filter: str = NORMALIZE) -> dict[str, object]:
    result = _run(
        [
            *FFMPEG,
            *"-f wav -protocol_whitelist file -i".split(),
            str(source),
            "-af",
            f"{audio_filter}:print_format=json",
            "-ar",
            str(RATE),
            *"-f null -".split(),
        ],
        source.parent,
    )
    output = result.stderr
    try:
        measurements: object = json.loads(output[output.rindex("{") : output.rindex("}") + 1])
        if not isinstance(measurements, dict):
            raise ValueError("not an object")
        return measurements
    except ValueError as error:
        raise RuntimeError("FFmpeg did not report loudness measurements.") from error


def _metric(measurements: dict[str, object], name: str) -> float:
    value = measurements.get(name)
    try:
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return float(value)
    except ValueError:
        pass
    raise RuntimeError(f"FFmpeg did not report a numeric {name}.")


def normalize_voice(voice: Path, destination: Path) -> None:
    """Verify the recording bytes, then produce 48 kHz PCM with AAC headroom."""
    with TemporaryDirectory() as scratch, snapshot(voice, Path(scratch)) as private:
        with private.open("rb") as stream:
            verify_recording(file_digest(stream, "sha256").hexdigest())
        measurements = _measure(private, VOICE_FILTER)
        stats = {
            option: _metric(measurements, key)
            for option, key in (
                ("measured_I", "input_i"),
                ("measured_TP", "input_tp"),
                ("measured_LRA", "input_lra"),
                ("measured_thresh", "input_thresh"),
                ("offset", "target_offset"),
            )
        }
        if not all(map(math.isfinite, stats.values())):
            raise ValueError("Recording has no measurable voice.")
        second_pass = ":".join(f"{key}={value}" for key, value in stats.items())
        _run(
            [
                *FFMPEG,
                *"-v error -f wav -protocol_whitelist file -i".split(),
                str(private),
                "-af",
                f"{VOICE_FILTER}:{second_pass}",
                "-ar",
                str(RATE),
                *"-c:a pcm_s32le -f wav".split(),
                str(destination.absolute()),
            ],
            Path(scratch),
        )


def _boxes(stream: BinaryIO, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    while start < end:
        stream.seek(start)
        header = stream.read(min(8, end - start))
        if len(header) != 8:
            raise ValueError("Truncated MP4 box header.")
        size, kind = struct.unpack(">I4s", header)
        width = 8
        if size == 1:
            extended = stream.read(min(8, end - start - width))
            if len(extended) != 8:
                raise ValueError("Truncated MP4 box length.")
            size = int.from_bytes(extended, "big")
            width = 16
        elif size == 0:
            size = end - start
        if not width <= size <= end - start:
            raise ValueError("Invalid MP4 box length.")
        yield kind, start + width, start + size
        start += size


def _one_box(stream: BinaryIO, start: int, end: int, kind: bytes) -> tuple[int, int]:
    matches = [(left, right) for name, left, right in _boxes(stream, start, end) if name == kind]
    if len(matches) != 1:
        raise ValueError(f"Expected one MP4 {kind.decode()} box.")
    return matches[0]


def _check_edits(stream: BinaryIO, start: int, end: int) -> None:
    # FFprobe can cap stream duration at media length for multi-cut edits.
    # Accept one play interval with optional leading empty time, never truncate later speech.
    for kind, left, right in _boxes(stream, start, end):
        if kind != b"edts":
            continue
        entry, stop = _one_box(stream, left, right, b"elst")
        stream.seek(entry)
        data = stream.read(min(stop - entry, 48))
        if len(data) >= 8 and data[0] in (0, 1):
            width = 8 if data[0] else 4
            count = int.from_bytes(data[4:8], "big")
            size = 2 * width + 4
            if count in (1, 2) and stop - entry == 8 + count * size:
                if count == 1 or data[8 + width : 8 + 2 * width] == b"\xff" * width:
                    continue
        raise ValueError("Cannot verify complex MP4 edit list.")


def _movie_duration(final: Path) -> tuple[float, int]:
    # Enforce self-contained tracks even when FFmpeg would ignore an external reference.
    with final.open("rb") as stream:
        end = os.fstat(stream.fileno()).st_size
        left, right = _one_box(stream, 0, end, b"ftyp")
        stream.seek(left)
        brand = stream.read(4)
        if right - left < 8 or not (
            brand in {b"isom", b"mp41", b"mp42", b"avc1", b"dash", b"M4V ", b"M4A "}
            or brand in (b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"iso7", b"iso8", b"iso9")
        ):
            raise ValueError("Expected an MP4 file type.")
        movie = _one_box(stream, 0, end, b"moov")
        for kind, left, right in _boxes(stream, *movie):
            if kind != b"trak":
                continue
            _check_edits(stream, left, right)
            media = _one_box(stream, left, right, b"mdia")
            info = _one_box(stream, *media, b"minf")
            references = _one_box(stream, *_one_box(stream, *info, b"dinf"), b"dref")
            left, right = references
            stream.seek(left)
            if right - left < 8 or stream.read(8) != b"\0\0\0\0\0\0\0\1":
                raise ValueError("Expected one self-contained MP4 data reference.")
            entry, stop = _one_box(stream, left + 8, right, b"url ")
            stream.seek(entry)
            if entry != left + 16 or stop != right or stop - entry != 4 or stream.read(4) != b"\0\0\0\1":
                raise ValueError("External MP4 data references are not allowed.")
        left, right = _one_box(stream, *movie, b"mvhd")
        stream.seek(left)
        header = stream.read(min(32, right - left))
        if len(header) >= 20 and header[0] == 0:
            scale, duration = struct.unpack_from(">II", header, 12)
        elif len(header) == 32 and header[0] == 1:
            scale, duration = struct.unpack_from(">IQ", header, 20)
        else:
            raise ValueError("Invalid MP4 movie header.")
        if not scale:
            raise ValueError("Invalid MP4 timescale.")
        return int(duration) / int(scale), int(scale)


def _presentation_samples(final: Path, max_seconds: int) -> tuple[int, int, int]:
    movie_duration, movie_timescale = _movie_duration(final)
    result = _run(
        [
            *"ffprobe -v error".split(),
            *MOV,
            "-show_entries",
            "stream=codec_type,duration,start_time:stream_disposition=attached_pic:format=duration,start_time",
            *"-of json -i".split(),
            str(final),
        ],
        final.parent,
        media="audio",
    )
    try:
        probe: object = json.loads(result.stdout)
    except ValueError as error:
        raise RuntimeError("FFprobe did not report MP4 streams.") from error
    if not isinstance(probe, dict) or not isinstance(streams := probe.get("streams"), list):
        raise RuntimeError("FFprobe did not report MP4 streams.")
    tracks = []
    pictures = 0
    for stream in streams:
        if not isinstance(stream, dict) or not isinstance(kind := stream.get("codec_type"), str):
            raise RuntimeError("FFprobe reported an invalid MP4 stream.")
        if kind == "audio":
            tracks.append(stream)
        elif kind == "video":
            disposition = stream.get("disposition")
            if not isinstance(disposition, dict):
                raise RuntimeError("FFprobe did not report the picture track disposition.")
            attached = disposition.get("attached_pic")
            if type(attached) is not int or attached not in (0, 1):
                raise RuntimeError("FFprobe reported an invalid picture track disposition.")
            pictures += attached == 0
    if len(tracks) != 1:
        raise ValueError("Expected exactly one MP4 audio track.")
    if pictures != 1:
        raise ValueError("Expected exactly one MP4 video track, excluding cover images.")
    try:
        audio, presentation = tracks[0], probe["format"]
        audio_end, format_end = (
            float(timeline["start_time"]) + float(timeline["duration"]) for timeline in (audio, presentation)
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("FFprobe did not report the MP4 presentation timeline.") from error
    end = max(movie_duration, format_end, audio_end)
    if not math.isfinite(format_end) or not 0 < audio_end <= end <= max_seconds:
        raise ValueError(f"Expected a finite MP4 audio presentation of at most {max_seconds} seconds.")
    return round(end * RATE), round(audio_end * RATE), movie_timescale


def _check_picture(final: Path, samples: int, movie_timescale: int) -> None:
    result = _run(
        [
            *"ffprobe -v error -err_detect explode".split(),
            *MOV,
            *"-select_streams V:0 -show_frames -show_entries".split(),
            "stream=time_base,r_frame_rate,start_pts,duration_ts:frame=pts,duration,pkt_duration",
            *"-of json -i".split(),
            str(final),
        ],
        final.parent,
        media="picture",
    )
    try:
        probe: object = json.loads(result.stdout)
    except ValueError as error:
        raise RuntimeError("FFprobe did not report the final picture timeline.") from error
    match probe:
        case {"streams": [dict(stream)], "frames": list(frames)}:
            pass
        case _:
            raise RuntimeError("FFprobe did not report the final picture timeline.")
    if not frames:
        raise ValueError("No decodable picture in the MP4.")
    match stream:
        case {
            "time_base": str(time_base),
            "r_frame_rate": str(frame_rate),
            "start_pts": int(start),
            "duration_ts": int(duration_ticks),
        } if type(start) is int and type(duration_ticks) is int:
            try:
                tick = Fraction(time_base)
                cadence = Fraction(1) / Fraction(frame_rate)
            except (ValueError, ZeroDivisionError) as error:
                raise RuntimeError("FFprobe reported an invalid picture time base or frame rate.") from error
        case _:
            raise RuntimeError("FFprobe did not report the picture timing fields.")
    if tick <= 0 or cadence <= 0:
        raise RuntimeError("FFprobe reported an invalid picture time base or frame rate.")
    end = start + duration_ticks

    # The stream bounds can trim decoded frames (MP4 edits), but cannot prove
    # coverage. A long sample duration cannot replace missing decoded frames.
    frame_ticks = math.ceil(cadence / tick)
    tolerance = Fraction(1, 30)  # one frame at the pack's render rate
    covered_until = None
    for frame in frames:
        if not isinstance(frame, dict):
            raise RuntimeError("FFprobe reported an invalid decoded picture frame.")
        pts = frame.get("pts")
        duration = frame.get("duration", frame.get("pkt_duration"))
        if type(pts) is not int or type(duration) is not int or duration <= 0:
            raise RuntimeError("FFprobe did not report a usable decoded frame's presentation interval.")
        left = max(pts, start, 0)
        right = min(pts + min(duration, frame_ticks), end)
        if right <= left:
            continue
        if covered_until is None:
            if left * tick > tolerance:
                raise ValueError(f"Picture coverage starts late at {float(left * tick):.3f}s.")
        elif left > covered_until:
            raise ValueError(f"Picture coverage has a gap at {float(covered_until * tick):.3f}s.")
        covered_until = right if covered_until is None else max(right, covered_until)
    if covered_until is None:
        raise ValueError("No decodable picture in the MP4.")
    presentation = Fraction(samples, RATE)
    picture_end = covered_until * tick
    # The movie header and edit lists can round the presentation end up by
    # one movie tick. Don't let a coarser custom clock widen the tolerance.
    rounding = Fraction(1, max(movie_timescale, 1000))
    if presentation - picture_end > tolerance + rounding:
        raise ValueError(
            f"Picture coverage ends at {float(picture_end):.3f}s, "
            f"before the {float(presentation):.3f}s presentation."
        )


def _check_silence(wav: Path, samples: int) -> None:
    run = index = 0
    try:
        with wave.open(str(wav)) as pcm:
            if not pcm.getnframes():
                raise ValueError("No decodable MP4 audio.")
            if pcm.getnframes() != samples or pcm.getframerate() != RATE or pcm.getsampwidth() != 4:
                raise RuntimeError("FFmpeg did not decode PCM for the full presentation.")
            channels = pcm.getnchannels()
            while data := pcm.readframes(8192):
                block = array("i", data)
                if sys.byteorder == "big":
                    block.byteswap()
                silent = (
                    (abs(sample) <= SILENCE for sample in block)
                    if channels == 1
                    else (
                        all(abs(sample) <= SILENCE for sample in frame) for frame in batched(block, channels)
                    )
                )
                for quiet in silent:
                    if quiet:
                        run += 1
                    elif run:
                        if index == run and run >= 3 * RATE // 4:
                            raise ValueError(f"Leading silence lasts {run / RATE:.3f}s at -45 dBFS.")
                        if run >= 3 * RATE // 2:
                            raise ValueError(
                                f"Internal silence at {(index - run) / RATE:.3f}s lasts {run / RATE:.3f}s."
                            )
                        run = 0
                    index += 1
    except (EOFError, OSError, wave.Error) as error:
        raise RuntimeError("FFmpeg did not produce readable decoded PCM.") from error
    if run == samples:
        raise ValueError("No audible audio in the MP4.")
    if run >= 3 * RATE // 4:
        raise ValueError(f"Trailing silence lasts {run / RATE:.3f}s at -45 dBFS.")


def _decode(final: Path, wav: Path, max_seconds: int, *, check_picture: bool) -> tuple[int, float, float]:
    final, wav = final.absolute(), wav.absolute()
    samples, audio_end, movie_timescale = _presentation_samples(final, max_seconds)
    if not audio_end:
        raise ValueError("No audio presentation in the MP4.")
    # Align decoded samples to the movie clock, trim codec padding, then fill the trailing gap.
    _run(
        [
            *FFMPEG,
            *"-v error -copyts -err_detect explode".split(),
            *MOV,
            "-i",
            str(final),
            *"-map 0:a:0 -af".split(),
            f"aresample={RATE}:async=1:min_hard_comp=0.00002:first_pts=0,"
            f"atrim=end_sample={audio_end},apad=whole_len={samples}",
            *"-c:a pcm_s32le -f wav".split(),
            str(wav),
        ],
        final.parent,
        media="audio",
    )
    _check_silence(wav, samples)
    measurements = _measure(wav)
    loudness, peak = (_metric(measurements, key) for key in ("input_i", "input_tp"))
    # loudnorm prints hundredths. At a boundary move the rounding midpoint
    # onto the limit, so e.g. -0.997 dBTP cannot hide behind "-1.00".
    for value, limit, key, unit, sign in (
        (loudness, -13, "input_i", "LUFS", -1),
        (loudness, -11, "input_i", "LUFS", 1),
        (peak, -1, "input_tp", "dBTP", 1),
    ):
        if value == limit:
            shifted = _measure(wav, f"volume={sign * 0.005}dB:precision=double,{NORMALIZE}")
            reading = _metric(shifted, key)
            if not math.isfinite(reading) or sign * (reading - limit) > 0:
                raise ValueError(f"Outside the {limit} {unit} limit before rounding.")
    if not math.isfinite(loudness) or not -13 <= loudness <= -11:
        raise ValueError(f"Expected -13 to -11 LUFS, measured {loudness:g} LUFS.")
    if not math.isfinite(peak) or peak > -1:
        raise ValueError(f"Expected true peak at most -1 dBTP, measured {peak:g} dBTP.")
    if check_picture:
        _check_picture(final, samples, movie_timescale)
    return round(samples * 1000 / RATE), loudness, peak


def decode_final(
    final: Path, wav: Path, *, max_seconds: int = VideoFormat.decoder_seconds, check_picture: bool = False
) -> int:
    """Validate a private MP4 snapshot and write its presented PCM for recognition."""
    duration_ms, _, _ = _decode(final, wav, max_seconds, check_picture=check_picture)
    return duration_ms


def _main() -> int:
    try:
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            with snapshot(Path(os.environ["REEL_ARTIFACT"]), directory) as private:
                limit = video_format(sys.argv[1:]).decoder_seconds
                _, loudness, peak = _decode(private, directory / "decoded.wav", limit, check_picture=True)
                print(f"Final audio: {loudness:g} LUFS, {peak:g} dBTP.")
    except ValueError as error:
        print(f"Final quality rejected: {error}", file=sys.stderr)
        return 1
    except (KeyError, OSError, RuntimeError) as error:
        print(f"Cannot check final quality: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main())
