from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from math import cos, isclose, radians, sin
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from reel.pipeline import AspectRatioCheck, AudioPresentCheck, DurationCheck, FormatCheck, MediaCheck


class ProbeMetadata(BaseModel):
    # ffprobe may emit additional metadata even with a restricted show_entries list.
    model_config = ConfigDict(strict=True, extra="ignore")


class StreamDisposition(ProbeMetadata):
    default: int = 0
    attached_pic: int = 0


class StreamSideData(ProbeMetadata):
    rotation: FiniteFloat | None = None


class MediaStream(ProbeMetadata):
    codec_type: str = ""
    codec_tag_string: str | None = None
    width: int = 0
    height: int = 0
    sample_aspect_ratio: str | None = None
    disposition: StreamDisposition = Field(default_factory=StreamDisposition)
    side_data_list: list[StreamSideData] = Field(default_factory=list)


class FormatTags(ProbeMetadata):
    major_brand: str = ""
    compatible_brands: str = ""


class MediaFormat(ProbeMetadata):
    format_name: str = ""
    duration: str | None = None
    tags: FormatTags = Field(default_factory=FormatTags)


class MediaProbe(ProbeMetadata):
    format: MediaFormat = Field(default_factory=MediaFormat)
    streams: list[MediaStream] = Field(default_factory=list)


def probe_command(artifact: Path) -> list[str]:
    entries = (
        "format=format_name,duration:format_tags=major_brand,compatible_brands:"
        "stream=codec_type,codec_tag_string,width,height,sample_aspect_ratio:"
        "stream_disposition=default,attached_pic:stream_side_data=rotation"
    )
    return [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-of",
        "json",
        "-show_entries",
        entries,
        "--",
        str(artifact),
    ]


MP4_BRANDS = {"mp41", "mp42", "avc1", "dash", "M4V ", "MSNV"}
ISO_BASE_MEDIA_BRANDS = {"isom", "iso2", "iso3", "iso4", "iso5", "iso6", "iso7", "iso8", "iso9"}
MP4_AV_SAMPLE_ENTRIES = {
    "video": {
        "apv1",
        "av01",
        "avc1",
        "avc3",
        "avs3",
        "dav1",
        "drac",
        "dvh1",
        "dva1",
        "dvav",
        "dvhe",
        "evc1",
        "FFV1",
        "hev1",
        "hvc1",
        "lvc1",
        "mp4v",
        "vc-1",
        "vp08",
        "vp09",
        "vvc1",
        "vvi1",
    },
    "audio": {
        ".mp3",
        "ac-3",
        "ac-4",
        "alac",
        "apac",
        "dtsc",
        "dtse",
        "dtsh",
        "dtsl",
        "ec-3",
        "fLaC",
        "fpcm",
        "ipcm",
        "mha1",
        "mhm1",
        "mlpa",
        "mp4a",
        "Opus",
    },
}


def box_payloads(
    stream: BinaryIO, hierarchy: tuple[bytes, ...], start: int, end: int
) -> Iterator[tuple[int, int]]:
    while end - start >= 8:
        stream.seek(start)
        header = stream.read(8)
        if len(header) != 8:
            return
        size = int.from_bytes(header[:4], "big")
        payload = start + 8
        if size == 1:
            extended_size = stream.read(8)
            if len(extended_size) != 8:
                return
            size = int.from_bytes(extended_size, "big")
            payload += 8
        elif size == 0:
            size = end - start

        box_end = start + size
        if not payload <= box_end <= end:
            return
        if header[4:] == hierarchy[0]:
            if len(hierarchy) == 1:
                yield payload, box_end
            else:
                yield from box_payloads(stream, hierarchy[1:], payload, box_end)
        start = box_end


def has_quicktime_track_handler(artifact: Path) -> bool:
    with artifact.open("rb") as stream:
        end = stream.seek(0, 2)
        for start, stop in box_payloads(stream, (b"moov", b"trak", b"mdia", b"hdlr"), 0, end):
            if stop - start >= 8:
                # After the version and flags, QuickTime writes a component type
                # (mhlr or dhlr). ISO Base Media reserves those four bytes as zero.
                stream.seek(start + 4)
                if stream.read(4) in {b"mhlr", b"dhlr"}:
                    return True
    return False


def format_matches(check: FormatCheck, probe: MediaProbe) -> bool:
    formats = probe.format.format_name.split(",")
    if check.format == "wav":
        return "wav" in formats
    brand = probe.format.tags.major_brand
    # ffprobe reports one demuxer name for MP4, QuickTime, M4A and 3GP.
    if "mp4" not in formats or brand == "qt  ":
        return False
    compatible = probe.format.tags.compatible_brands
    compatible_brands = {compatible[offset : offset + 4] for offset in range(0, len(compatible), 4)}
    if brand not in MP4_BRANDS | ISO_BASE_MEDIA_BRANDS and not compatible_brands & {"mp41", "mp42"}:
        return False

    # Brand declarations can identify candidates, but each media track still
    # needs a sample entry used by MP4.
    tracks = [
        stream
        for stream in probe.streams
        if stream.codec_type in MP4_AV_SAMPLE_ENTRIES and not stream.disposition.attached_pic
    ]
    return bool(tracks) and all(
        stream.codec_tag_string in MP4_AV_SAMPLE_ENTRIES[stream.codec_type] for stream in tracks
    )


def check_aspect_ratio(check: AspectRatioCheck, streams: list[MediaStream]) -> str | None:
    video = [
        stream for stream in streams if stream.codec_type == "video" and not stream.disposition.attached_pic
    ]
    defaults = [stream for stream in video if stream.disposition.default]
    primary = defaults or video
    if len(primary) != 1:
        return "could not identify a unique primary video stream"
    stream = primary[0]
    if stream.width <= 0 or stream.height <= 0:
        return "video dimensions are unavailable"
    sample_ratio = stream.sample_aspect_ratio
    try:
        pixels = (
            Fraction(1)
            if sample_ratio in {None, "N/A", "0:1"}
            else Fraction((sample_ratio or "").replace(":", "/"))
        )
    except (ValueError, ZeroDivisionError):
        return "video sample aspect ratio is invalid"
    if pixels <= 0:
        return "video sample aspect ratio is invalid"
    ratio = Fraction(stream.width, stream.height) * pixels
    expected = Fraction(check.width, check.height)
    rotation = next((item.rotation for item in stream.side_data_list if item.rotation is not None), 0)
    if rotation % 90 == 0:
        if rotation % 180:
            ratio = 1 / ratio
        if ratio == expected:
            return None
        actual = f"{ratio.numerator}:{ratio.denominator}"
    else:
        # The display frame is the bounding rectangle of the rotated image.
        angle = radians(rotation % 180)
        horizontal, vertical = abs(cos(angle)), abs(sin(angle))
        display_ratio = (ratio * horizontal + vertical) / (ratio * vertical + horizontal)
        if isclose(display_ratio, expected, rel_tol=1e-9):
            return None
        actual = f"{display_ratio:.6g}:1"
    return f"display aspect ratio is {actual}, expected {check.width}:{check.height}"


def check_duration(check: DurationCheck, value: str | None) -> str | None:
    try:
        duration = Decimal(value or "")
    except InvalidOperation:
        return "container duration is unavailable"
    if not duration.is_finite() or duration < 0:
        return "container duration is invalid"
    if check.min_seconds is not None and duration < Decimal(str(check.min_seconds)):
        return f"duration {duration} seconds is below {check.min_seconds} seconds"
    if check.max_seconds is not None and duration > Decimal(str(check.max_seconds)):
        return f"duration {duration} seconds exceeds {check.max_seconds} seconds"
    return None


def media_check_failure(check: MediaCheck, probe: MediaProbe, artifact: Path) -> str | None:
    match check:
        case FormatCheck():
            if not format_matches(check, probe):
                brand = probe.format.tags.major_brand
                return (
                    f"expected {check.format} content, found {probe.format.format_name!r} (brand {brand!r})"
                )
            if check.format == "mp4" and has_quicktime_track_handler(artifact):
                return "expected mp4 content, found a QuickTime track handler"
        case AspectRatioCheck():
            return check_aspect_ratio(check, probe.streams)
        case DurationCheck():
            return check_duration(check, probe.format.duration)
        case AudioPresentCheck():
            if not any(stream.codec_type == "audio" for stream in probe.streams):
                return "no audio stream was found"
    return None
