"""Select the pack's media contract from trusted pipeline command arguments."""

from dataclasses import dataclass
from typing import NamedTuple


class Layout(NamedTuple):
    # Top-left coordinates shared by SVG and AppKit. Drawings are always 1000-square.
    width: int
    height: int
    art_x: int
    art_y: int
    card_x: int
    card_y: int
    card_width: int
    card_height: int = 236
    radius: int = 48


@dataclass(frozen=True)
class VideoFormat:
    name: str = "Short"
    layout: Layout = Layout(1080, 1920, 40, 290, 60, 1380, 960)
    min_take_seconds: int = 0
    max_take_seconds: int = 90
    decoder_seconds: int = 91
    final_key: str = "final"


def video_format(args: list[str]) -> VideoFormat:
    match args:
        case []:
            return VideoFormat()
        case ["--long"]:
            # Short commands must not read or fingerprint the Long-only settings.
            from long_format import long_format

            return long_format()
        case _:
            raise ValueError("Expected no format argument for Short or --long for Long.")
