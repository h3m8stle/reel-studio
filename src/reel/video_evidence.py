"""Generate and read the reproducible evidence bundle for a video review."""

from hashlib import file_digest
from pathlib import Path
from re import fullmatch, split
from struct import pack
from subprocess import DEVNULL, PIPE, Popen
from zlib import compress, crc32

from pydantic import Field, TypeAdapter

from reel.channel import ReelError, Sha256Hex
from reel.pipeline import StrictModel

WIDTH = 320
HEIGHT = 320
LABEL_HEIGHT = 24
TILE_COUNT = 9
INTERVAL_MS = 2000
DIGITS = {
    "0": (7, 5, 5, 5, 7),
    "1": (2, 6, 2, 2, 7),
    "2": (7, 1, 7, 4, 7),
    "3": (7, 1, 7, 1, 7),
    "4": (5, 5, 7, 1, 1),
    "5": (7, 4, 7, 1, 7),
    "6": (7, 4, 7, 5, 7),
    "7": (7, 1, 1, 1, 1),
    "8": (7, 5, 7, 5, 7),
    "9": (7, 5, 7, 1, 7),
    ":": (0, 2, 0, 2, 0),
    ".": (0, 0, 0, 0, 2),
}


class Cue(StrictModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(min_length=1)


class Frame(StrictModel):
    sheet: int = Field(ge=1)
    tile: int = Field(ge=1, le=TILE_COUNT)
    time_ms: int = Field(ge=0)

    @property
    def timestamp(self) -> str:
        minutes, fraction = divmod(self.time_ms, 60_000)
        seconds, milliseconds = divmod(fraction, 1000)
        return f"{minutes:02}:{seconds:02}.{milliseconds:03}"


class Evidence(StrictModel):
    final_sha256: Sha256Hex
    frames: list[Frame] = Field(min_length=1)
    narration: list[Cue]
    subtitles: list[Cue]

    @classmethod
    def read(cls, directory: Path) -> "Evidence":
        try:
            index_path = directory / "index.json"
            if index_path.is_symlink() or not index_path.is_file():
                raise ValueError("Expected a regular index.json file.")
            evidence = cls.model_validate_json(index_path.read_bytes())
            if any(cue.end_ms <= cue.start_ms for cue in (*evidence.narration, *evidence.subtitles)):
                raise ValueError("A cue ends before or at its start.")
            for index, frame in enumerate(evidence.frames):
                if (frame.sheet, frame.tile, frame.time_ms) != (
                    index // TILE_COUNT + 1,
                    index % TILE_COUNT + 1,
                    index * INTERVAL_MS,
                ):
                    raise ValueError("Frame index does not match the contact sheet sequence.")
            images = evidence.images(directory)
            expected = {"index.json", "narration.json", "subtitles.srt", *(image.name for image in images)}
            entries = tuple(directory.iterdir())
            if {entry.name for entry in entries} != expected or any(
                entry.is_symlink() or not entry.is_file() for entry in entries
            ):
                raise ValueError("Expected only the indexed contact sheets and timed text.")
            transcript = CUES.validate_json((directory / "narration.json").read_bytes())
            subtitles = subtitle_cues((directory / "subtitles.srt").read_text(encoding="utf-8-sig"))
            if transcript != evidence.narration or subtitles != evidence.subtitles:
                raise ValueError("The timed text does not match the evidence index.")
            for image in images:
                with image.open("rb") as stream:
                    if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                        raise ValueError(f"Expected a PNG contact sheet at {image.name}.")
            return evidence
        except (ValueError, OSError, ReelError) as error:
            raise ReelError(f"Invalid video review evidence: {error}") from error

    def images(self, directory: Path) -> tuple[Path, ...]:
        return tuple(directory / f"sheet-{sheet}.png" for sheet in range(1, self.frames[-1].sheet + 1))


CUES = TypeAdapter(list[Cue])


def srt_time(value: str) -> int:
    match = fullmatch(r"(\d\d):(\d\d):(\d\d),(\d\d\d)", value)
    if match is None:
        raise ReelError(f"Invalid subtitle timestamp {value!r}.")
    hours, minutes, seconds, milliseconds = map(int, match.groups())
    if minutes >= 60 or seconds >= 60:
        raise ReelError(f"Invalid subtitle timestamp {value!r}.")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds


def subtitle_cues(text: str) -> list[Cue]:
    cues = []
    for block in split(r"\n[ \t]*\n", text.strip()):
        if not block:
            continue
        lines = block.splitlines()
        if len(lines) < 3 or not (timing := fullmatch(r"(\S+) --> (\S+)", lines[1])):
            raise ReelError(f"Invalid SRT cue {lines[0]!r}.")
        start, end = map(srt_time, timing.groups())
        cues.append(Cue(start_ms=start, end_ms=end, text="\n".join(lines[2:])))
    return cues


def png_chunk(kind: bytes, contents: bytes) -> bytes:
    return pack(">I", len(contents)) + kind + contents + pack(">I", crc32(kind + contents))


def write_sheet(destination: Path, tiles: list[tuple[Frame, bytes]]) -> None:
    """Compose a 3×3 RGB PNG. The bitmap timestamp avoids optional FFmpeg font filters."""
    stride = 3 * WIDTH * 3
    height = 3 * (HEIGHT + LABEL_HEIGHT)
    pixels = bytearray(stride * height)
    for frame, rgb in tiles:
        row, column = divmod(frame.tile - 1, 3)
        first = row * (HEIGHT + LABEL_HEIGHT) * stride + column * WIDTH * 3
        for line in range(HEIGHT):
            offset = first + line * stride
            pixels[offset : offset + WIDTH * 3] = rgb[line * WIDTH * 3 : (line + 1) * WIDTH * 3]
        for character, glyph in enumerate(frame.timestamp):
            for glyph_row, bits in enumerate(DIGITS[glyph]):
                for glyph_column in range(3):
                    if bits & (4 >> glyph_column):
                        x = 6 + character * 12 + glyph_column * 3
                        y = HEIGHT + 4 + glyph_row * 3
                        for line in range(3):
                            offset = first + (y + line) * stride + x * 3
                            pixels[offset : offset + 9] = b"\xff" * 9
    scanlines = b"".join(b"\0" + pixels[offset : offset + stride] for offset in range(0, len(pixels), stride))
    destination.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", pack(">IIBBBBB", WIDTH * 3, height, 8, 2, 0, 0, 0))
        + png_chunk(b"IDAT", compress(scanlines))
        + png_chunk(b"IEND", b"")
    )


def extract_evidence(final: Path, narration: Path, subtitles: Path, destination: Path) -> None:
    """Pack command helper. Narration uses millisecond cues and subtitles use SRT."""
    cues = CUES.validate_json(narration.read_bytes())
    subtitle_text = subtitles.read_text(encoding="utf-8-sig")
    with final.open("rb") as source:
        final_digest = file_digest(source, "sha256").hexdigest()
    destination.mkdir()
    frames: list[Frame] = []
    tiles: list[tuple[Frame, bytes]] = []
    frame_bytes = WIDTH * HEIGHT * 3
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-i",
        str(final.resolve()),
        "-an",
        "-vf",
        f"fps=1/2:start_time=0:round=up,scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2",
        "-pix_fmt",
        "rgb24",
        "-threads",
        "1",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    with Popen(command, cwd=destination, stdin=DEVNULL, stdout=PIPE, shell=False) as process:
        if process.stdout is None:
            raise ReelError("FFmpeg did not open its frame pipe.")
        while rgb := process.stdout.read(frame_bytes):
            if len(rgb) != frame_bytes:
                raise ReelError("FFmpeg returned an incomplete video frame.")
            index = len(frames)
            frame = Frame(
                sheet=index // TILE_COUNT + 1, tile=index % TILE_COUNT + 1, time_ms=index * INTERVAL_MS
            )
            frames.append(frame)
            tiles.append((frame, rgb))
            if len(tiles) == TILE_COUNT:
                write_sheet(destination / f"sheet-{frame.sheet}.png", tiles)
                tiles.clear()
        if process.wait() != 0 or not frames:
            raise ReelError("FFmpeg could not extract video frames.")
    if tiles:
        write_sheet(destination / f"sheet-{frames[-1].sheet}.png", tiles)
    evidence = Evidence(
        final_sha256=final_digest, frames=frames, narration=cues, subtitles=subtitle_cues(subtitle_text)
    )
    (destination / "index.json").write_text(evidence.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (destination / "narration.json").write_text(
        CUES.dump_json(cues, indent=2).decode() + "\n", encoding="utf-8"
    )
    (destination / "subtitles.srt").write_text(subtitle_text, encoding="utf-8")
