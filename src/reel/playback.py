"""Pack-declared continuous playback criteria and the owner's G3 receipts."""

from dataclasses import dataclass
from hashlib import sha256
from os import fdopen, fstat
from pathlib import Path
from stat import S_ISREG
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, ValidationError, model_validator

from reel.artifacts import ArtifactHashes, open_artifact_nofollow
from reel.channel import Name, ReelError, Sha256Hex, independent_file
from reel.fingerprint import digest_payload
from reel.pipeline import Stage, StrictModel
from reel.storage import write_atomically

PLAYBACK_DECLARATION = "reel-g3-playback.txt"
_HEADER = b"reel:g3-playback:v1"
_RECEIPT = "g3-playback.json"


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("Use a single line of printable text.")
    return value


type PlaybackText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1), AfterValidator(_printable)
]
type PlaybackResult = Literal["pass", "finding", "unavailable"]


class _Span(StrictModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def _validate_order(self) -> Self:
        if self.end_ms <= self.start_ms:
            raise ValueError("A playback span must end after it starts.")
        return self

    def describe(self) -> str:
        return f"{_time(self.start_ms)}–{_time(self.end_ms)}"


def _time(ms: int) -> str:
    minutes, ms = divmod(ms, 60_000)
    seconds, ms = divmod(ms, 1000)
    return f"{minutes:02}:{seconds:02}.{ms:03}"


class _Criterion(StrictModel):
    id: Name
    intervals: list[_Span] = Field(min_length=1, max_length=2)
    keep: PlaybackText
    change: PlaybackText

    @model_validator(mode="after")
    def _validate_pair(self) -> Self:
        if len(self.intervals) == 2 and self.intervals[0] == self.intervals[1]:
            raise ValueError("A comparison requires two distinct playback spans.")
        return self


class _Declaration(StrictModel):
    final: Name
    criteria: list[_Criterion] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_ids(self) -> Self:
        if len({item.id for item in self.criteria}) != len(self.criteria):
            raise ValueError("Playback criterion IDs must be unique.")
        return self


class _Observation(StrictModel):
    result: PlaybackResult
    reason: PlaybackText


class _Receipts(StrictModel):
    revisions: dict[Sha256Hex, dict[Name, _Observation]] = Field(default_factory=dict)


def _read_receipts(video: Path) -> _Receipts:
    try:
        descriptor = open_artifact_nofollow(video, Path(_RECEIPT))
    except FileNotFoundError:
        return _Receipts()
    with fdopen(descriptor, "rb") as stream:
        info = fstat(stream.fileno())
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ReelError("The G3 playback receipt must be an independent regular file.")
        try:
            return _Receipts.model_validate_json(stream.read())
        except ValidationError as error:
            raise ReelError(f"Invalid G3 playback receipt: {error}") from error


@dataclass(frozen=True)
class PlaybackReview:
    path: Path
    sha256: str
    g3_revision: str
    revision: str
    criteria: list[_Criterion]
    results: dict[str, _Observation]
    _receipts: _Receipts

    def _pending(self) -> list[str]:
        return [criterion.id for criterion in self.criteria if criterion.id not in self.results]

    def require_recorded(self) -> None:
        pending = self._pending()
        if pending:
            raise ReelError(f"Record continuous playback for {', '.join(pending)} before approving G3.")

    def record(
        self,
        video: Path,
        revision: str,
        criterion: str,
        result: PlaybackResult,
        reason: str,
        *,
        approved: bool,
    ) -> None:
        if revision != self.revision:
            raise ReelError("Playback does not match the requested revision. Run reel gate show again.")
        if approved and not self._pending():
            raise ReelError("Playback is already recorded for this approved G3 revision.")
        if not any(item.id == criterion for item in self.criteria):
            raise ReelError(f"Unknown playback criterion {criterion!r}. Run reel gate show.")
        try:
            observation = _Observation(result=result, reason=reason)
        except ValidationError as error:
            raise ReelError("Recording playback requires a non-blank, printable reason.") from error
        self.results[criterion] = observation
        self._receipts.revisions[revision] = self.results
        target = independent_file(video / _RECEIPT, "G3 playback receipt")
        write_atomically(
            target, (self._receipts.model_dump_json(indent=2) + "\n").encode(), staging=video / ".staging"
        )

    def describe(self, *, waiting: bool) -> list[str]:
        lines = [
            f"Playback MP4: {self.path}",
            f"Playback SHA-256: {self.sha256}",
            f"Playback G3 revision: {self.g3_revision}",
            f"Playback revision: {self.revision}",
            "Technical checks, sampled frames and ASR are not continuous playback or proof of listening.",
        ]
        if not self.results and self._receipts.revisions:
            lines.append("Previous playback receipt is stale and does not apply to this revision.")
        for item in self.criteria:
            observation = self.results.get(item.id)
            status = "not recorded"
            if observation is not None:
                basis = (
                    "not confirmed by playback with sound"
                    if observation.result == "unavailable"
                    else "played with sound"
                )
                status = f"{observation.result} ({basis})"
            spans = " ↔ ".join(span.describe() for span in item.intervals)
            lines.extend(
                (f"  {item.id}: {status} — {spans}", f"    Keep: {item.keep}", f"    Change: {item.change}")
            )
            if observation is not None:
                lines.append(f"    Reason: {observation.reason}")
        if waiting or self._pending():
            lines.append("Play at normal speed with sound, then record each result with reel gate playback.")
        return lines


@dataclass(frozen=True)
class PlaybackPlan:
    final: str
    criteria: list[_Criterion]
    declaration_sha256: str


def read_playback_plan(declaration: Path, stage: Stage) -> PlaybackPlan | None:
    with declaration.open("rb") as stream:
        header = stream.readline(len(_HEADER) + 2)
        if header not in (_HEADER, _HEADER + b"\n", _HEADER + b"\r\n"):
            return None  # A legacy uses entry with this name is not an opt-in.
        if stage.foreach is not None:
            raise ReelError(f"Stage {stage.id!r} cannot opt into G3 playback with foreach.")
        contents = stream.read()
    try:
        plan = _Declaration.model_validate_json(contents)
    except ValidationError as error:
        raise ReelError(f"Invalid G3 playback declaration in {declaration}: {error}") from error
    final = stage.produces.get(plan.final)
    if final is None or not final.media or Path(final.path).suffix.lower() != ".mp4":
        raise ReelError(f"Playback final {plan.final!r} must name an MP4 media artifact produced at G3.")
    return PlaybackPlan(plan.final, plan.criteria, sha256(contents).hexdigest())


def playback_review(
    video: Path,
    plan: PlaybackPlan,
    revision: str,
    paths: dict[str, Path],
    hashes: dict[str, ArtifactHashes],
) -> PlaybackReview:
    digest = hashes[plan.final]
    if digest.kind != "file":
        raise ReelError(f"Playback final {plan.final!r} must be a promoted MP4 file.")
    path = independent_file(paths[plan.final], "Playback MP4")
    playback_revision = digest_payload([revision, digest.official, plan.declaration_sha256])
    receipts = _read_receipts(video)
    results = receipts.revisions.get(playback_revision, {})
    return PlaybackReview(
        path, digest.official, revision, playback_revision, plan.criteria, results, receipts
    )
