"""Example command stages; packs own the drawing backend and presentation settings."""

import json
import os
import subprocess
import sys
import wave
from dataclasses import asdict
from hashlib import file_digest, sha256
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Annotated, BinaryIO, Literal, Self, cast
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from reel.captions import CaptionCue, CaptionPresentation, CaptionRange, CaptionRevisionInputs, CaptionTrack
from reel.channel import ReelError, channel_path, independent_file

Positive = Annotated[int, Field(gt=0)]
NonNegative = Annotated[int, Field(ge=0)]


class Layout(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    style: Literal["stable", "emphasis"]
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{3}$")]
    raster: Literal["native", "svg"]
    canvas: tuple[Positive, Positive]
    art: tuple[NonNegative, NonNegative, Positive]
    card: tuple[NonNegative, NonNegative, Positive, Positive]
    font: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    font_size: Positive
    line_height: Positive
    frame_rate: Annotated[int, Field(gt=0, le=120)]

    @model_validator(mode="after")
    def validate_layout(self) -> Self:
        width, height = self.canvas
        x, y, card_width, card_height = self.card
        art_x, art_y, art_size = self.art
        if width % 2 or height % 2 or max(width, height) > 4096:
            raise ValueError("Example canvases must have even dimensions no greater than 4096.")
        if x + card_width > width or y + card_height > height:
            raise ValueError("Caption card must fit inside the canvas.")
        if not art_size <= 2 * min(art_x, art_y, width - art_x, height - art_y):
            raise ValueError("Artwork must fit inside the canvas.")
        if not self.font_size <= self.line_height <= card_height:
            raise ValueError("Font and line height must fit inside the caption card.")
        return self


def _local(root: Path, name: str) -> Path:
    path = Path(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or any(part.startswith("-") for part in path.parts)
        or any(category(char).startswith("C") for char in name)
    ):
        raise ReelError(f"Expected a safe relative pack or staging path, got {name!r}.")
    return channel_path(root, root / path)


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def _rasterize(
    layout: Layout, renderer: Path, presentation: CaptionPresentation, duration_ms: int, scratch: Path
) -> list[tuple[str, int]]:
    images: dict[tuple[tuple[str, ...], CaptionRange | None] | None, str] = {}
    cards: dict[str, dict[str, object] | None] = {}
    timeline = []

    def frame(ms: int) -> int:
        return (ms * layout.frame_rate + 999) // 1000

    def append(cue: CaptionCue | None, start_ms: int, end_ms: int) -> None:
        frames = frame(end_ms) - frame(start_ms)
        if frames == 0:
            if cue is not None:
                raise ReelError(
                    f"Caption interval {start_ms}–{end_ms} ms has no frame at {layout.frame_rate} fps."
                )
            return
        key = None if cue is None else (cue.lines, cue.emphasis)
        if key not in images:
            filename = f"card-{len(images)}.png"
            cards[filename] = asdict(cue) if cue is not None else None
            images[key] = filename
        timeline.append((images[key], frames))

    position = 0
    for cue in presentation.cues:
        append(None, position, cue.start_ms)
        append(cue, cue.start_ms, cue.end_ms)
        position = cue.end_ms
    append(None, position, duration_ms)
    (scratch / "cards.json").write_text(
        json.dumps({"layout": layout.model_dump(), "cards": cards}, ensure_ascii=False), encoding="utf-8"
    )
    subprocess.run(["osascript", "-l", "JavaScript", str(renderer)], shell=False, check=True, cwd=scratch)
    if layout.raster == "svg":
        subprocess.run(
            ["sips", "-s", "format", "png", "--out", ".", *(f"{Path(name).stem}.svg" for name in cards)],
            shell=False,
            check=True,
            cwd=scratch,
            stdout=subprocess.DEVNULL,
        )
    return timeline


def _preview(
    presentation: CaptionPresentation, layout: Layout, renderer: Path, voice_path: Path, directory: Path
) -> None:
    with wave.open(str(voice_path), "rb") as voice:
        rate = voice.getframerate()
        duration_ms = voice.getnframes() * 1000 // rate
    if duration_ms == 0 or presentation.cues[-1].end_ms > duration_ms:
        raise ReelError("A nonempty recording must cover all caption intervals.")
    directory.mkdir()
    with TemporaryDirectory(dir=directory.parent) as temporary:
        scratch = Path(temporary)
        timeline = _rasterize(layout, renderer, presentation, duration_ms, scratch)
        movie = directory / "preview.mp4"
        command = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "image2pipe",
            "-framerate",
            str(layout.frame_rate),
            "-c:v",
            "png",
            "-i",
            "pipe:0",
            "-i",
            str(voice_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-metadata:s:a:0",
            f"language={layout.language}",
            "-movflags",
            "+faststart",
            str(movie),
        ]
        with subprocess.Popen(command, stdin=subprocess.PIPE, shell=False) as encoder:
            with cast(BinaryIO, encoder.stdin) as media_pipe:
                for image, frames in timeline:
                    pixels = (scratch / image).read_bytes()
                    for _ in range(frames):
                        media_pipe.write(pixels)
            if status := encoder.wait():
                raise subprocess.CalledProcessError(status, command)
        presentation.record_preview(movie, directory / "revision.json")


def _recipe(settings: Path, renderer: Path, speech: Path) -> tuple[Layout, CaptionRevisionInputs]:
    layout_bytes = settings.read_bytes()
    layout = Layout.model_validate_json(layout_bytes)
    params = json.loads(os.environ.get("REEL_PARAMS", "{}"))
    if "caption_style" in params:
        style = params["caption_style"]
        if style not in ("plain", "emphasis"):
            raise ReelError(f"Unknown caption style {style!r}; expected 'plain' or 'emphasis'.")
        layout = layout.model_copy(update={"style": "stable" if style == "plain" else "emphasis"})
    renderer_recipe = bytes.fromhex(_digest(Path(__file__))) + bytes.fromhex(_digest(renderer))
    return layout, CaptionRevisionInputs(
        layout=sha256(layout_bytes).hexdigest(),
        renderer=sha256(renderer_recipe).hexdigest(),
        speech=_digest(speech),
    )


def main(args: list[str]) -> None:
    pack = Path.cwd()
    staging = Path(os.environ["REEL_STAGING"]).resolve(strict=True)
    if len(args) == 3 and args[0] == "voice":
        copyfile(_local(pack, args[1]), independent_file(_local(staging, args[2]), "Voice output"))
        return
    inputs = TypeAdapter(dict[str, Path]).validate_json(os.environ["REEL_INPUTS"])
    track = CaptionTrack.model_validate_json(inputs["brief"].read_bytes())
    if len(args) == 2 and args[0] == "export":
        export = independent_file(_local(staging, args[1]), "Caption export")
        export.write_text(track.to_srt(), encoding="utf-8")
        return
    match args:
        case ["preview", settings, renderer_name, speech_name, folder]:
            speech = inputs[speech_name].resolve(strict=True)
            renderer = _local(pack, renderer_name)
            layout, recipe = _recipe(_local(pack, settings), renderer, speech)
            directory = _local(staging, folder)
            _preview(track.present(layout.style, inputs=recipe), layout, renderer, speech, directory)
        case ["final", settings, renderer_name, speech_name, preview_name, caption_name, movie]:
            output = independent_file(_local(staging, movie), "Final MP4")
            speech = inputs[speech_name].resolve(strict=True)
            layout, recipe = _recipe(_local(pack, settings), _local(pack, renderer_name), speech)
            presentation = track.present(layout.style, inputs=recipe)
            review = inputs[preview_name].resolve(strict=True)
            preview = presentation.verify_preview(
                channel_path(review, review / "preview.mp4"), channel_path(review, review / "revision.json")
            )
            if inputs[caption_name].read_text(encoding="utf-8") != track.to_srt():
                raise ReelError("Separate caption export does not match the current track.")
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(preview),
                    "-map",
                    "0",
                    "-c",
                    "copy",
                    "-metadata",
                    f"comment={presentation.revision}",
                    "-movflags",
                    "+faststart",
                    str(output),
                ],
                shell=False,
                check=True,
            )
        case _:
            raise ReelError("Expected a voice, export, preview, or final command and declared paths.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (KeyError, OSError, ReelError, ValueError, wave.Error, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot make caption sample: {error}")
