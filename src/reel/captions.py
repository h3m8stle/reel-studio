"""Renderer-neutral phrase grouping and preview binding for opt-in caption packs."""

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import file_digest, sha256
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal, Self
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

from reel.channel import ReelError, Sha256Hex


class _CaptionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _SourceCue(_CaptionModel):
    start_ms: int = Field(ge=0)
    end_ms: int
    text: str

    @model_validator(mode="after")
    def validate_cue(self) -> Self:
        if self.end_ms <= self.start_ms:
            raise ValueError("A source caption needs a nonempty time interval.")
        if any(
            not line or line != line.strip() or line.splitlines() != [line] for line in self.text.split("\n")
        ):
            raise ValueError("A source caption needs nonempty, unpadded text on each line.")
        return self


class _TextSpan(_CaptionModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)


class _Target(_TextSpan):
    start_ms: int | None = None
    end_ms: int | None = None
    trusted: bool = False


class _Group(_CaptionModel):
    cue_count: int = Field(gt=0)
    breaks: Annotated[tuple[int, ...], Field(strict=False)] = ()
    protected: Annotated[tuple[_TextSpan, ...], Field(strict=False)] = ()
    targets: Annotated[tuple[_Target, ...], Field(strict=False)] = ()


class CaptionRevisionInputs(_CaptionModel):
    """Digests of the layout/style, actual speech take, and pack renderer recipe."""

    layout: Sha256Hex
    speech: Sha256Hex
    renderer: Sha256Hex


class _PreviewStamp(_CaptionModel):
    caption_revision: Sha256Hex
    media_sha256: Sha256Hex


@dataclass(frozen=True)
class CaptionRange:
    """Zero-based line and Unicode code-point range [start, end)."""

    line: int
    start: int
    end: int


@dataclass(frozen=True)
class CaptionCue:
    """One visual interval. Draw every line, even when emphasizing text."""

    start_ms: int
    end_ms: int
    lines: tuple[str, ...]
    emphasis: CaptionRange | None = None


@dataclass(frozen=True)
class CaptionPresentation:
    revision: str
    cues: tuple[CaptionCue, ...]

    def record_preview(self, media: Path, stamp: Path) -> None:
        """Bind the exact preview artifact to the plan that rendered it."""
        record = _PreviewStamp(caption_revision=self.revision, media_sha256=_media_digest(media))
        stamp.write_text(record.model_dump_json() + "\n", encoding="ascii")

    def verify_preview(self, media: Path, stamp: Path) -> Path:
        """Return the reviewed media only after verifying its content and current plan."""
        try:
            record = _PreviewStamp.model_validate_json(stamp.read_bytes())
        except ValidationError as error:
            raise ReelError("Invalid caption preview stamp. Regenerate the preview.") from error
        if record.caption_revision != self.revision:
            raise ReelError("Caption preview is stale. Regenerate the preview before rendering.")
        if record.media_sha256 != _media_digest(media):
            raise ReelError("Caption preview media differs from its stamp. Regenerate the preview.")
        return media


@dataclass(frozen=True)
class _Phrase:
    cue: CaptionCue
    targets: tuple[tuple[_Target, CaptionRange], ...]


class CaptionTrack(_CaptionModel):
    """Timed source text and a pack-authored, lossless grouping plan."""

    source: Annotated[tuple[_SourceCue, ...], Field(strict=False, min_length=1)]
    groups: Annotated[tuple[_Group, ...], Field(strict=False, min_length=1)]
    joiner: Literal["", " "] = " "
    _phrases: tuple[_Phrase, ...] = PrivateAttr()

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if any(right.start_ms < left.end_ms for left, right in pairwise(self.source)):
            raise ValueError("Source captions must be ordered and cannot overlap.")
        if sum(group.cue_count for group in self.groups) != len(self.source):
            raise ValueError("Caption groups must cover the whole source exactly once.")
        # Compile once, validating the pack's line breaks and spans before any renderer runs.
        offset = 0
        result = []
        for group in self.groups:
            end = offset + group.cue_count
            cues = self.source[offset:end]
            text = self.joiner.join(cue.text.replace("\n", self.joiner) for cue in cues)
            result.append(_group_phrase(cues[0].start_ms, cues[-1].end_ms, text, group))
            offset = end
        self._phrases = tuple(result)
        return self

    def present(
        self, style: Literal["stable", "emphasis"], *, inputs: CaptionRevisionInputs
    ) -> CaptionPresentation:
        """Build visual cues and bind their source to mandatory pack input identities."""
        if style not in {"stable", "emphasis"}:
            raise ReelError(f"Unknown caption presentation style: {style!r}.")
        revision = sha256(b"reel-caption-presentation-v2\0" + style.encode() + b"\0")
        revision.update(sha256(inputs.model_dump_json().encode()).digest())
        revision.update(self.model_dump_json().encode())
        return CaptionPresentation(
            revision.hexdigest(),
            tuple(cue for phrase in self._phrases for cue in _presentation_cues(phrase, style == "emphasis")),
        )

    @property
    def phrases(self) -> tuple[CaptionCue, ...]:
        """The full grouped timed text, independent of visual emphasis and export format."""
        return tuple(phrase.cue for phrase in self._phrases)

    def to_srt(self) -> str:
        """Export all text and phrase times, never the intermediate visual intervals."""
        return "\n".join(
            f"{index}\n{_srt_time(cue.start_ms)} --> {_srt_time(cue.end_ms)}\n" + "\n".join(cue.lines) + "\n"
            for index, cue in enumerate(self.phrases, 1)
        )


def _group_phrase(start_ms: int, end_ms: int, text: str, group: _Group) -> _Phrase:
    cuts = (0, *group.breaks, len(text))
    if any(not 0 <= left < right <= len(text) for left, right in pairwise(cuts)):
        raise ValueError("Caption line breaks must be ordered and strictly inside the phrase.")
    if any(_splits_mark(text, cut) for cut in group.breaks):
        raise ValueError("A caption line break cannot split a combining sequence.")
    lines = []
    origins = []
    for left, right in pairwise(cuts):
        segment = text[left:right]
        leading = segment.lstrip()
        line = leading.rstrip()
        if not line:
            raise ValueError("Caption line breaks must leave nonempty lines.")
        lines.append(line)
        origins.append(left + len(segment) - len(leading))

    def locate(span: _TextSpan) -> CaptionRange:
        selected = text[span.start : span.end]
        if not (
            span.start < span.end <= len(text)
            and selected
            and selected == selected.strip()
            and not _splits_mark(text, span.start)
            and not _splits_mark(text, span.end)
        ):
            raise ValueError("Caption spans must select whole, unpadded text.")
        for index, (origin, line) in enumerate(zip(origins, lines, strict=True)):
            if origin <= span.start < span.end <= origin + len(line):
                return CaptionRange(index, span.start - origin, span.end - origin)
        raise ValueError("A caption line break cannot split a protected or emphasized span.")

    for span in group.protected:
        locate(span)
    targets = tuple((target, locate(target)) for target in group.targets)
    return _Phrase(CaptionCue(start_ms, end_ms, tuple(lines)), targets)


def _splits_mark(text: str, offset: int) -> bool:
    return 0 <= offset < len(text) and category(text[offset]).startswith("M")


def _media_digest(path: Path) -> str:
    with path.open("rb") as media:
        return file_digest(media, "sha256").hexdigest()


def _srt_time(milliseconds: int) -> str:
    seconds, millis = divmod(milliseconds, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02},{millis:03}"


def _presentation_cues(phrase: _Phrase, emphasize: bool) -> Iterator[CaptionCue]:
    cue = phrase.cue
    intervals = _trusted_intervals(phrase) if emphasize and phrase.targets else ()
    position = cue.start_ms
    for start, end, text_range in intervals:
        if position < start:
            yield CaptionCue(position, start, cue.lines)
        yield CaptionCue(start, end, cue.lines, text_range)
        position = end
    if position < cue.end_ms:
        yield CaptionCue(position, cue.end_ms, cue.lines)


def _trusted_intervals(phrase: _Phrase) -> list[tuple[int, int, CaptionRange]]:
    intervals = []
    for target, text_range in phrase.targets:
        start, end = target.start_ms, target.end_ms
        # One untrustworthy target makes the whole phrase stable, not just that word.
        if not (
            target.trusted
            and start is not None
            and end is not None
            and phrase.cue.start_ms <= start < end <= phrase.cue.end_ms
        ):
            return []
        intervals.append((start, end, text_range))
    intervals.sort(key=lambda interval: interval[0])
    return [] if any(first[1] > second[0] for first, second in pairwise(intervals)) else intervals
