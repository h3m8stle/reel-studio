from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path

from pydantic import BaseModel, Field

from reel.pipeline import AspectRatioCheck, AudioPresentCheck, DurationCheck, FormatCheck, MediaCheck


class StreamDisposition(BaseModel):
    default: int = 0
    attached_pic: int = 0


class StreamSideData(BaseModel):
    rotation: int | None = None


class MediaStream(BaseModel):
    codec_type: str | None = None
    width: int = 0
    height: int = 0
    sample_aspect_ratio: str | None = None
    disposition: StreamDisposition = Field(default_factory=StreamDisposition)
    side_data_list: list[StreamSideData] = Field(default_factory=list)


class MediaFormat(BaseModel):
    format_name: str = ""
    duration: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class MediaProbe(BaseModel):
    format: MediaFormat = Field(default_factory=MediaFormat)
    streams: list[MediaStream] = Field(default_factory=list)


def probe_command(artifact: Path) -> list[str]:
    entries = (
        "format=format_name,duration:format_tags=major_brand,compatible_brands:"
        "stream=codec_type,width,height,sample_aspect_ratio:"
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


def format_matches(check: FormatCheck, detected: MediaFormat) -> bool:
    formats = detected.format_name.split(",")
    if check.format == "wav":
        return "wav" in formats
    brand = detected.tags.get("major_brand", "")
    # ffprobe reports one demuxer name for MP4, QuickTime, M4A and 3GP.
    if "mp4" not in formats or brand == "qt  ":
        return False
    if brand in {
        "isom",
        "iso2",
        "iso3",
        "iso4",
        "iso5",
        "iso6",
        "iso7",
        "iso8",
        "iso9",
        "mp41",
        "mp42",
        "avc1",
        "dash",
        "M4V ",
        "MSNV",
    }:
        return True
    # Match four-character brands so generic ISO compatibility alone does not imply MP4.
    compatible = detected.tags.get("compatible_brands", "")
    return any(compatible[offset : offset + 4] in {"mp41", "mp42"} for offset in range(0, len(compatible), 4))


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
    rotation = next((item.rotation for item in stream.side_data_list if item.rotation is not None), 0)
    if rotation % 90:
        return f"video rotation {rotation} is not a multiple of 90 degrees"
    if rotation % 180:
        ratio = 1 / ratio
    if ratio != Fraction(check.width, check.height):
        return (
            f"display aspect ratio is {ratio.numerator}:{ratio.denominator}, "
            f"expected {check.width}:{check.height}"
        )
    return None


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


def media_check_failure(check: MediaCheck, probe: MediaProbe) -> str | None:
    match check:
        case FormatCheck():
            if not format_matches(check, probe.format):
                brand = probe.format.tags.get("major_brand")
                return (
                    f"expected {check.format} content, found {probe.format.format_name!r} (brand {brand!r})"
                )
        case AspectRatioCheck():
            return check_aspect_ratio(check, probe.streams)
        case DurationCheck():
            return check_duration(check, probe.format.duration)
        case AudioPresentCheck():
            if not any(stream.codec_type == "audio" for stream in probe.streams):
                return "no audio stream was found"
    return None
