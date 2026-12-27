"""Cross-review: a second agent reviews what a stage made before its gate (ADR-0017).

A reviewer runs in a fresh scratch directory and reads copies of the artifacts
in its `needs`, the brief and its pack files (prompt aside, the rubric). It never
receives the maker's log, `BLOCKED.md` or reasoning. Under ADR-0002 this is
isolation by what the harness passes; the artifact guard (integrity.py) still
verifies afterwards that the official artifacts were left alone.

The reviewer writes defects to `review.json`; it has no verdict field. Code
validates the file, computes the verdict and decides whether the maker runs
again or the gate opens with a reason.
"""

from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import islice
from json import JSONDecodeError, dumps, loads
from pathlib import Path
from re import fullmatch
from typing import Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from pydantic import Field, TypeAdapter, ValidationError

from reel.channel import Name, ReelError, Sha256Hex
from reel.integrity import ArtifactCopy, DirectoryCopy, read_copy, write_copy
from reel.pipeline import BLOCKED_FILENAME, RubricSeverities, Severity, StrictModel, relative_path
from reel.video_evidence import Evidence, Frame, MeaningText, VisualChecks, timestamp

# Defaults to tune on real Shorts; making them channel settings needs the owner's approval.
MAX_REVIEWS = 5
# A round is one maker run caused by a review: at most four reruns for five reviews.
MAX_ROUNDS = MAX_REVIEWS - 1
# All agent runs of a gate cycle, retries included.
MAX_RUNS = 12

VISUAL_REVIEW_ITEM = "visual-review"

SEVERITY_RANK: dict[Severity, int] = {"minor": 0, "major": 1, "blocker": 2}
NON_BLANK = {"type": "string", "pattern": "\\S"}
REVIEW_SCHEMA: dict[str, object] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["defects"],
    "properties": {
        "defects": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "location", "excerpt", "suggestion", "target"],
                "properties": {
                    "code": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]*$"},
                    "severity": {"enum": list(SEVERITY_RANK)},
                    "location": NON_BLANK,
                    "excerpt": NON_BLANK,
                    "suggestion": NON_BLANK,
                    "target": NON_BLANK,
                    "status": {"enum": ["open", "resolved"]},
                },
            },
        },
        "visual_meaning": {"type": "array"},
        "cannot_judge": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["item", "reason"],
                "properties": {"item": NON_BLANK, "reason": NON_BLANK},
            },
        },
    },
}
REVIEW_VALIDATOR = Draft202012Validator(REVIEW_SCHEMA)


type Escalation = Literal[
    "round_cap", "run_cap", "no_progress", "cannot_judge", "reviewer_failed", "repair_failed"
]

ESCALATION_TEXT: dict[Escalation, str] = {
    "round_cap": f"the cap of {MAX_REVIEWS} reviews was reached",
    "run_cap": f"the cap of {MAX_RUNS} agent runs was reached",
    "no_progress": "the same defects came back after a rerun",
    "cannot_judge": "the reviewer could not judge a required or unknown rubric item",
    "reviewer_failed": "the reviewer failed past its retries",
    "repair_failed": "the video repair could not continue",
}


def video_defect_identity(code: str, excerpt: str, target: str, location: str) -> tuple[str, ...]:
    # Visual anchors have already been validated to quote the exact frame timestamp.
    if location.startswith(("tile:", "time:")):
        location = f"time:{excerpt}"
    return code, excerpt, target, location


class DefectKey(StrictModel):
    """A text defect, identified by code and whitespace-normalised excerpt."""

    code: str
    excerpt: str

    def as_list(self) -> list[str]:
        return [self.code, self.excerpt]


class VideoDefectKey(DefectKey):
    """A video defect adds the location of its evidence and the repair target."""

    location: str
    target: str

    @property
    def identity(self) -> tuple[str, ...]:
        return video_defect_identity(self.code, self.excerpt, self.target, self.location)

    def as_list(self) -> list[str]:
        return [*super().as_list(), self.location, self.target]


type AcceptedDefectKey = DefectKey | VideoDefectKey


class Acceptance(StrictModel):
    """An owner's `reel approve --accept-defects`, kept with the revision it approved."""

    revision: str
    reason: str
    escalation: Escalation | None
    defects: list[AcceptedDefectKey] = Field(default_factory=list)


class InvalidReviewError(ReelError):
    """The review file does not satisfy the cross-review contract."""


def normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


@dataclass(frozen=True)
class Defect:
    code: str
    severity: Severity
    location: str
    excerpt: str
    suggestion: str
    target: str
    status: Literal["open", "resolved"] = "open"

    def identity(self, *, video: bool) -> tuple[str, ...]:
        excerpt = normalize_whitespace(self.excerpt)
        if video:
            return video_defect_identity(self.code, excerpt, self.target, self.location)
        return self.code, excerpt, self.target

    @property
    def repair_target(self) -> tuple[str, str | None]:
        match = fullmatch(r"([a-z0-9][a-z0-9_-]*)(?:\[([a-z0-9][a-z0-9_-]*)\])?", self.target)
        if match is None:
            raise InvalidReviewError(f"The review file has an invalid target {self.target!r}.")
        return match[1], match[2]

    def key(self, *, video: bool) -> AcceptedDefectKey:
        excerpt = normalize_whitespace(self.excerpt)
        if video:
            return VideoDefectKey(code=self.code, excerpt=excerpt, location=self.location, target=self.target)
        return DefectKey(code=self.code, excerpt=excerpt)

    @property
    def blocking(self) -> bool:
        return self.status == "open" and self.severity != "minor"

    def as_json(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "location": self.location,
            "excerpt": self.excerpt,
            "suggestion": self.suggestion,
            "target": self.target,
            "status": self.status,
        }


class ReviewCounts(StrictModel):
    rounds: int = Field(ge=0)
    reviews: int = Field(ge=0)
    runs: int = Field(ge=0)


class CrossReviewState(StrictModel):
    """The cross-review loop of one gate cycle (ADR-0017). Only owner actions reset it."""

    # Maker runs caused by a review; separate from `failures` and `review_round`.
    rounds: int = Field(default=0, ge=0)
    # Agent runs of the maker and its reviewer in this cycle, retries included.
    runs: int = Field(default=0, ge=0)
    # Video-only media binding; text review revisions do not include it.
    media_revision: Sha256Hex | None = None
    # Explicit owner escalation can offer unreviewed media without reusing an old review file.
    waived_media_revision: Sha256Hex | None = None
    # Successfully promoted reviews, independent of repairs. Absent in legacy text review state.
    reviews: int | None = Field(default=None, ge=0)
    approved_counts: ReviewCounts | None = None
    pending_defects: tuple[Defect, ...] | None = None
    repair_promoted: bool = False
    # Verdict key of the review that caused the last maker rerun.
    triggered_by: Sha256Hex | None = None
    # Why the gate opened with blocking defects open, or without a review.
    escalation: Escalation | None = None
    # Set with each round and cleared when the maker's rerun completes, so only that
    # rerun receives the defects; any other maker run starts a fresh review.
    round_pending: bool = False
    # Kept across cycles: an accepted defect raised again costs no round.
    acceptances: list[Acceptance] = Field(default_factory=list)

    @property
    def accepted(self) -> tuple[AcceptedDefectKey, ...]:
        return self.accepted_defects()

    def accepted_defects(self, *, before_latest: bool = False) -> tuple[AcceptedDefectKey, ...]:
        acceptances: Iterable[Acceptance] = self.acceptances
        if before_latest and self.acceptances:
            acceptances = islice(self.acceptances, len(self.acceptances) - 1)
        keys = {tuple(key.as_list()): key for item in acceptances for key in item.defects}
        return tuple(keys[name] for name in sorted(keys))

    @property
    def repair_stopped(self) -> bool:
        return bool(self.pending_defects) and self.escalation in {"run_cap", "repair_failed"}

    def reset_cycle(self) -> None:
        """Start a new gate cycle after an owner action, keeping accepted defects."""
        self.rounds = 0
        self.runs = 0
        if self.reviews is not None:
            self.reviews = 0
        self.triggered_by = None
        self.escalation = None
        self.finish_repair()

    def finish_repair(self) -> None:
        self.round_pending = False
        self.pending_defects = None
        self.repair_promoted = False


class VisualAssessment(StrictModel):
    id: Name
    result: Literal["supported", "contradiction", "misleading", "insufficient_evidence"]
    frames_ms: list[int]
    seen: MeaningText
    correction: MeaningText | None = None


VISUAL_ASSESSMENTS = TypeAdapter(list[VisualAssessment])


class VisualBinding(StrictModel):
    """Evidence context recorded by the harness, never asserted by the reviewer."""

    final_sha256: Sha256Hex
    checks: VisualChecks


class VideoReviewOrigin(StrictModel):
    """Hashes recorded at promotion: the review file and its final/evidence pair."""

    review_sha256: Sha256Hex
    media_revision: Sha256Hex


class UnmappedDefect(StrictModel):
    """Unresolved history, not a finding or a repair target for the current media."""

    defect: Defect
    origin: VideoReviewOrigin


UNMAPPED_DEFECTS = TypeAdapter(tuple[UnmappedDefect, ...])


@dataclass(frozen=True)
class PreviousVideoReview:
    origin: VideoReviewOrigin
    open_defects: tuple[Defect, ...]
    unmapped: tuple[UnmappedDefect, ...] = ()


@dataclass(frozen=True)
class UnjudgedItem:
    item: str
    reason: str


@dataclass(frozen=True)
class Review:
    defects: tuple[Defect, ...]
    cannot_judge: tuple[UnjudgedItem, ...]
    # Defects the owner accepted on an earlier revision; they no longer block.
    accepted: tuple[AcceptedDefectKey, ...] = ()
    video: bool = False
    visual_meaning: tuple[VisualAssessment, ...] = ()
    visual_binding: VisualBinding | None = None
    unmapped: tuple[UnmappedDefect, ...] = ()

    @property
    def needs_owner(self) -> bool:
        # Rubrics do not declare optional items, and visual findings never route automatic repairs.
        return bool(self.cannot_judge or self.unmapped) or any(
            item.result != "supported" for item in self.visual_meaning
        )

    @property
    def open_defects(self) -> tuple[Defect, ...]:
        return tuple(defect for defect in self.defects if defect.status == "open")

    @property
    def blocking(self) -> tuple[Defect, ...]:
        if not self.accepted:
            return tuple(defect for defect in self.defects if defect.blocking)
        if self.video:
            accepted = {key.identity for key in self.accepted if isinstance(key, VideoDefectKey)}
            return tuple(
                defect
                for defect in self.defects
                if defect.blocking and defect.identity(video=True) not in accepted
            )
        return tuple(
            defect
            for defect in self.defects
            if defect.blocking and defect.key(video=self.video) not in self.accepted
        )

    @property
    def minor(self) -> tuple[Defect, ...]:
        return tuple(defect for defect in self.open_defects if defect.severity == "minor")

    @property
    def verdict_key(self) -> str:
        """Identify the open blocking defects, so the same verdict is recognised again."""
        identities = sorted(defect.identity(video=self.video) for defect in self.blocking)
        return sha256(dumps(identities, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class ReviewerRun:
    """What validating one run of a review stage needs."""

    severities: RubricSeverities
    target: str
    # The open defects of the review that caused the last maker rerun, from the second review on.
    previous: tuple[Defect, ...] | None
    owner_note: str | None = None
    video_targets: dict[str, tuple[str, ...] | None] | None = None
    final_digest: str | None = None
    reviewed_artifacts: tuple[str, ...] = ()
    previous_video: PreviousVideoReview | None = None


def validate_video_anchor(defect: Defect, evidence: Evidence) -> Frame | None:
    kind, _, location = defect.location.partition(":")
    excerpt = normalize_whitespace(defect.excerpt)
    if kind in {"tile", "time"}:
        frames = {
            f"{frame.sheet}:{frame.tile}" if kind == "tile" else frame.timestamp: frame
            for frame in evidence.frames
        }
        if (frame := frames.get(location)) is None:
            raise InvalidReviewError(
                f"Video defect {defect.code!r} has invalid location {defect.location!r}."
            )
        if excerpt != frame.timestamp:
            raise InvalidReviewError(
                f"The excerpt of video defect {defect.code!r} must quote {frame.timestamp}."
            )
        return frame
    if kind not in {"narration", "subtitle"}:
        raise InvalidReviewError(f"Video defect {defect.code!r} has invalid location {defect.location!r}.")
    cues = evidence.narration if kind == "narration" else evidence.subtitles
    anchored = [cue for cue in cues if location == f"{cue.start_ms}-{cue.end_ms}"]
    if not anchored:
        raise InvalidReviewError(f"Video defect {defect.code!r} has invalid location {defect.location!r}.")
    if not any(excerpt in normalize_whitespace(cue.text) for cue in anchored):
        raise InvalidReviewError(f"The excerpt of video defect {defect.code!r} is absent at its location.")
    return None


def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidReviewError("The review file repeats a key.")
    return result


def parse_review(
    contents: bytes, severities: RubricSeverities, *, frozen: bool = False, promoted: bool = False
) -> Review:
    """Read a review file against its schema and the rubric's severity table.

    A frozen review was validated against the rubric of its time, which may have
    changed since; it is read for display without the rubric's rules.
    """
    try:
        data = loads(contents.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (UnicodeDecodeError, JSONDecodeError) as error:
        raise InvalidReviewError(f"The review file is not UTF-8 JSON: {error}") from error
    binding = None
    if promoted and isinstance(data, dict) and "visual_binding" in data:
        try:
            binding = VisualBinding.model_validate(data.pop("visual_binding"))
        except ValidationError as error:
            raise InvalidReviewError(f"Invalid promoted visual evidence: {error}") from error
    unmapped: tuple[UnmappedDefect, ...] = ()
    if promoted and isinstance(data, dict) and "unmapped_defects" in data:
        try:
            unmapped = UNMAPPED_DEFECTS.validate_json(dumps(data.pop("unmapped_defects")))
        except ValidationError as error:
            raise InvalidReviewError(f"Invalid unmapped defect history: {error}") from error
    mismatch = best_match(REVIEW_VALIDATOR.iter_errors(data))
    if mismatch is not None or not isinstance(data, dict):
        where = "/".join(str(part) for part in mismatch.absolute_path) if mismatch else ""
        detail = mismatch.message if mismatch else "expected an object"
        raise InvalidReviewError(f"The review file does not match its schema at /{where}: {detail}")
    defects = []
    for entry in data["defects"]:
        code = entry["code"]
        fixed = severities.severities.get(code)
        if frozen:
            given: Severity | None = entry.get("severity")
            defects.append(
                Defect(
                    code,
                    given or fixed or "major",
                    entry["location"],
                    entry["excerpt"],
                    entry["suggestion"],
                    entry["target"],
                    entry.get("status", "open"),
                )
            )
            continue
        if fixed is None:
            raise InvalidReviewError(
                f"The review file uses a defect code the rubric does not define: {code!r}."
            )
        severity: Severity = entry.get("severity", fixed)
        if SEVERITY_RANK[severity] < SEVERITY_RANK[fixed]:
            raise InvalidReviewError(
                f"The review file lowers defect {code!r} to {severity}; the rubric fixes it at {fixed}."
            )
        defects.append(
            Defect(
                code,
                severity,
                entry["location"],
                entry["excerpt"],
                entry["suggestion"],
                entry["target"],
                entry.get("status", "open"),
            )
        )
    items = tuple(UnjudgedItem(entry["item"], entry["reason"]) for entry in data.get("cannot_judge", []))
    try:
        visual_meaning = VISUAL_ASSESSMENTS.validate_python(data.get("visual_meaning", []))
    except ValidationError as error:
        raise InvalidReviewError(f"Invalid visual meaning assessment: {error}") from error
    if promoted:
        if binding is None:
            if visual_meaning:
                raise InvalidReviewError("Promoted visual meaning assessments require a visual binding.")
        elif len(visual_meaning) != len(binding.checks) or {item.id for item in visual_meaning} != {
            check.id for check in binding.checks
        }:
            raise InvalidReviewError("Promoted visual meaning must assess each bound check exactly once.")
    return Review(
        tuple(defects), items, visual_meaning=tuple(visual_meaning), visual_binding=binding, unmapped=unmapped
    )


def freeze_review(contents: bytes, review: Review) -> bytes:
    """Freeze the effective severities and the context of any visual meaning assessment."""
    data = loads(contents.decode("utf-8"))
    if review.unmapped:
        data["unmapped_defects"] = [entry.model_dump(mode="json") for entry in review.unmapped]
        data["defects"] = [defect.as_json() for defect in review.defects]
    else:
        for entry, defect in zip(data["defects"], review.defects, strict=True):
            entry["severity"] = defect.severity
    if review.visual_binding is not None:
        data["visual_binding"] = review.visual_binding.model_dump(mode="json", exclude_none=True)
        data["visual_meaning"] = [
            item.model_dump(mode="json", exclude_none=True) for item in review.visual_meaning
        ]
    return (dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def bind_visual_meaning(review: Review, evidence: Evidence | None) -> Review:
    if evidence is None or not evidence.visual_checks:
        if review.visual_meaning:
            raise InvalidReviewError("Visual meaning assessments require declared visual checks.")
        return review
    checks = evidence.visual_checks
    by_id = {item.id: item for item in review.visual_meaning}
    if len(by_id) != len(review.visual_meaning) or by_id.keys() - {check.id for check in checks}:
        raise InvalidReviewError("Visual meaning assessments must refer to distinct declared visual checks.")
    ordered_times = [frame.time_ms for frame in evidence.frames]
    frame_times = set(ordered_times)
    assessments = []
    for check in checks:
        item = by_id.get(check.id)
        if item is None:
            first = bisect_left(ordered_times, check.start_ms)
            if first < len(ordered_times) and ordered_times[first] < check.end_ms:
                raise InvalidReviewError(f"Missing visual meaning assessment for {check.id!r}.")
            # A structural coverage gap is knowable without asking a reviewer to interpret the video.
            assessments.append(
                VisualAssessment(
                    id=check.id,
                    result="insufficient_evidence",
                    frames_ms=[],
                    seen="No indexed frame in the needed span.",
                    correction="Inspect the final at this moment or provide representative frames from it.",
                )
            )
            continue
        if len(set(item.frames_ms)) != len(item.frames_ms) or any(
            moment not in frame_times or not check.start_ms <= moment < check.end_ms
            for moment in item.frames_ms
        ):
            raise InvalidReviewError(f"Visual check {check.id!r} cites a repeated or out-of-range frame.")
        if item.result != "insufficient_evidence" and not item.frames_ms:
            raise InvalidReviewError(
                f"Visual check {check.id!r} requires an indexed frame in its interval, "
                "or record insufficient_evidence."
            )
        if item.result != "supported" and item.correction is None:
            raise InvalidReviewError(f"Visual check {check.id!r} requires a correction or evidence request.")
        assessments.append(item)
    return replace(
        review,
        visual_meaning=tuple(assessments),
        visual_binding=VisualBinding(final_sha256=evidence.final_sha256, checks=checks),
    )


def validate_video_target(
    defect: Defect, evidence: Evidence, video_targets: dict[str, tuple[str, ...] | None]
) -> None:
    """Apply the same anchor and target rules to new and saved repairs."""
    label = f"defect {defect.code!r} at {defect.location!r}"
    stage_id, item = defect.repair_target
    items = video_targets.get(stage_id)
    allowed_item = item is None if items is None else item in items
    if stage_id not in video_targets or not allowed_item:
        raise InvalidReviewError(f"The review file has an invalid target {defect.target!r} for {label}.")
    frame = validate_video_anchor(defect, evidence)
    if frame is None and item is not None:
        raise InvalidReviewError(
            f"Scene repair requires an indexed frame for {label}; "
            "report cannot_judge if the evidence cannot identify the scene."
        )
    if frame is not None and (
        evidence.scene_spans is not None or any(items is not None for items in video_targets.values())
    ):
        mapped = evidence.scene_target(frame.time_ms)
        if mapped is None or mapped in video_targets:
            raise InvalidReviewError(
                f"Cannot identify a unique repair scene at {frame.timestamp} for {label}; "
                "report cannot_judge instead of guessing a target."
            )
        if defect.target != mapped:
            raise InvalidReviewError(
                f"The review file targets {defect.target!r} for {label}, "
                f"but the frame at {frame.timestamp} belongs to {mapped!r}."
            )


def text_anchor_matches(defect: Defect, normalized_texts: list[str]) -> bool:
    excerpt = normalize_whitespace(defect.excerpt)
    return any(excerpt in text for text in normalized_texts)


def _unmapped_previous_defects(
    previous: tuple[Defect, ...], evidence: Evidence
) -> dict[tuple[str, ...], Defect]:
    unmapped = {}
    for defect in previous:
        if not defect.location.startswith(("tile:", "time:")) or defect.repair_target[1] is None:
            continue
        moment = fullmatch(r"([0-9]{2,}):([0-5][0-9])\.([0-9]{3})", normalize_whitespace(defect.excerpt))
        if moment is not None:
            minutes, seconds, milliseconds = map(int, moment.groups())
            if evidence.scene_target((minutes * 60 + seconds) * 1000 + milliseconds) is None:
                unmapped[defect.identity(video=True)] = defect
    return unmapped


def validate_review(
    review: Review,
    *,
    target: str,
    artifact_texts: Iterable[str],
    previous: tuple[Defect, ...] | None,
    evidence: Evidence | None = None,
    video_targets: dict[str, tuple[str, ...] | None] | None = None,
    previous_video: PreviousVideoReview | None = None,
    required_items: Iterable[str] = (),
) -> Review:
    """Validate the review and bind visual assessments to the evidence for promotion."""
    review = bind_visual_meaning(review, evidence)
    texts = [normalize_whitespace(text) for text in artifact_texts]
    video = evidence is not None and video_targets is not None
    seen: set[tuple[str, ...]] = set()
    carried = {defect.identity(video=video) for defect in previous or ()}
    carried_anchors = (
        {(*defect.identity(video=False), defect.location) for defect in previous or ()} if video else set()
    )
    unmapped = (
        _unmapped_previous_defects(previous_video.open_defects, evidence)
        if evidence is not None
        and video
        and previous_video is not None
        and VISUAL_REVIEW_ITEM in required_items
        and any(item.item == VISUAL_REVIEW_ITEM for item in review.cannot_judge)
        else {}
    )
    historical: set[tuple[str, ...]] = set()
    for defect in review.defects:
        label = f"defect {defect.code!r} at {defect.location!r}"
        identity = defect.identity(video=video)
        if identity in seen:
            raise InvalidReviewError(f"The review file repeats {label}.")
        seen.add(identity)
        if (old := unmapped.get(identity)) is not None and old.location == defect.location:
            # A resolved claim cannot settle a scene the reviewer says it could not judge.
            historical.add(identity)
            continue
        if evidence is not None and video_targets is not None:
            # Only an unchanged resolved anchor can refer to evidence removed by the repair.
            if (
                defect.status == "open"
                or (*defect.identity(video=False), defect.location) not in carried_anchors
            ):
                validate_video_target(defect, evidence, video_targets)
        elif defect.target != target:
            raise InvalidReviewError(
                f"The review file targets stage {defect.target!r} with {label}; use {target!r}."
            )
        if identity not in carried:
            if defect.status == "resolved":
                raise InvalidReviewError(
                    f"The review file resolves {label}, which no previous review raised."
                )
            if previous is not None and defect.severity != "blocker":
                raise InvalidReviewError(f"After the first review, new {label} must be a blocker.")
        if evidence is None and defect.status == "open" and not text_anchor_matches(defect, texts):
            raise InvalidReviewError(f"The excerpt of {label} does not occur in the reviewed artifacts.")
    missing = carried - seen
    missing.difference_update(unmapped)
    if missing:
        codes = ", ".join(sorted(repr(identity[0]) for identity in missing))
        raise InvalidReviewError(f"The review file must mark each previous defect open or resolved: {codes}.")
    if previous_video is None:
        return review
    retained = tuple(
        UnmappedDefect(defect=defect, origin=previous_video.origin)
        for identity, defect in unmapped.items()
        if identity in historical or identity not in seen
    )
    return replace(
        review,
        defects=tuple(defect for defect in review.defects if defect.identity(video=True) not in historical)
        if historical
        else review.defects,
        unmapped=(*previous_video.unmapped, *retained),
    )


type ReviewDecision = Literal["clear", "rerun"] | Escalation


def decide_review(record: CrossReviewState, review: Review, runs_per_round: int) -> ReviewDecision:
    """Decide what follows a review: the gate opens clear, the maker runs again, or the owner decides."""
    if review.needs_owner:
        return "cannot_judge"
    if not review.blocking:
        return "clear"
    if record.runs + runs_per_round > MAX_RUNS:
        return "run_cap"
    if review.verdict_key == record.triggered_by:
        return "no_progress"
    if record.rounds >= MAX_ROUNDS or (not review.video and (record.reviews or 0) >= MAX_REVIEWS):
        return "round_cap"
    return "rerun"


def artifact_texts(paths: Iterable[Path]) -> list[str]:
    """Return the UTF-8 text of each file in the given artifacts, directories included."""
    texts = []
    for path in paths:
        files = sorted(item for item in path.rglob("*") if item.is_file()) if path.is_dir() else [path]
        for item in files:
            try:
                texts.append(item.read_bytes().decode("utf-8"))
            except UnicodeDecodeError:
                continue
    return texts


def defects_json(defects: Iterable[Defect]) -> str:
    return dumps([defect.as_json() for defect in defects], ensure_ascii=False, indent=2) + "\n"


@dataclass(frozen=True)
class ReviewerInputs:
    artifacts: dict[str, Path]
    used_files: dict[str, Path]
    inline_files: dict[Path, ArtifactCopy] | None


def _validate_review_entry(name: str, copy: ArtifactCopy, entry: str, *, inline: bool) -> None:
    if inline:
        try:
            entry.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ReelError(f"OMP requires UTF-8 evidence filenames in {name!r}: {entry!r}.") from error
    lowered = entry.casefold()
    if lowered == BLOCKED_FILENAME.casefold() or lowered.endswith(".log"):
        raise ReelError(f"Review input {name!r} contains a log or {BLOCKED_FILENAME}: {entry}.")
    if isinstance(copy, DirectoryCopy):
        for child_name, child in copy.entries.items():
            _validate_review_entry(name, child, child_name, inline=inline)


def copy_reviewer_inputs(
    scratch: Path,
    artifacts: dict[str, Path],
    used_files: dict[str, Path],
    *,
    video: Path,
    pack_dir: Path,
    inline: bool,
    read_only: tuple[str, ...] = (),
) -> ReviewerInputs:
    """Copy inputs under `scratch/inputs/<artifact>/` and pack files under `scratch/pack/`."""
    contents: dict[Path, ArtifactCopy] | None = {} if inline else None
    copied_artifacts = {}
    for name, source in artifacts.items():
        copy = read_copy(source, root=video)
        _validate_review_entry(name, copy, source.name, inline=inline)
        target = scratch / "inputs" / name / source.name
        target.parent.mkdir(parents=True)
        write_copy(copy, target)
        if name in read_only:
            for path in (target, *target.rglob("*")):
                path.chmod(path.stat().st_mode & ~0o222)
        copied_artifacts[name] = target
        if contents is not None:
            contents[target] = copy
    copied_files = {}
    for name, source in used_files.items():
        target = scratch / "pack" / relative_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        copy = read_copy(source, root=pack_dir)
        write_copy(copy, target)
        if contents is not None:
            contents[target] = copy
        copied_files[name] = target
    return ReviewerInputs(copied_artifacts, copied_files, contents)


type ReviewVerdict = Literal["clear", "blocking", "escalated", "not_reviewed", "frozen"]


@dataclass(frozen=True)
class CrossReviewSummary:
    """What `reel status` and `reel gate show` report about a gate's cross-review."""

    verdict: ReviewVerdict
    escalation: Escalation | None
    rounds: int
    reviews: int
    runs: int
    blocking: tuple[Defect, ...] = ()
    minor: tuple[Defect, ...] = ()
    cannot_judge: tuple[str, ...] = ()
    accepted: tuple[Acceptance, ...] = ()
    error: str | None = None
    visual_meaning: tuple[VisualAssessment, ...] = ()
    visual_binding: VisualBinding | None = None
    pending_escalation: Escalation | None = None
    repair_error: str | None = None
    unmapped: tuple[UnmappedDefect, ...] = ()


def summarize_cross_review(
    record: CrossReviewState | None,
    review: Review | None,
    severities: RubricSeverities | None,
    *,
    frozen: bool = False,
    legacy_reviews: int | None = None,
    decision: ReviewDecision | None = None,
) -> CrossReviewSummary:
    """Summarise a gate's cross-review from its record and its current review, if any."""
    record = record or CrossReviewState()
    escalation = record.escalation
    unjudged = []
    if review is not None and severities is not None:
        for entry in review.cannot_judge:
            label = ""
            if entry.item in severities.required:
                label = " (required)"
            elif not frozen:
                label = " (unknown rubric item)"
            unjudged.append(f"{entry.item}{label}: {entry.reason}")
    pending_escalation: Escalation | None = None
    if escalation is not None:
        verdict: ReviewVerdict = "escalated"
    elif review is None:
        verdict = "not_reviewed"
    elif frozen:
        verdict = "frozen"
    elif decision == "rerun":
        verdict = "blocking"
    elif decision is not None and decision != "clear":
        verdict = "escalated"
        pending_escalation = decision
    else:
        verdict = "clear"
    counts = record.approved_counts if frozen else None
    if counts is None:
        reviews = record.reviews if record.reviews is not None else legacy_reviews
        if reviews is None:
            reviews = MAX_REVIEWS if escalation == "round_cap" else record.rounds + (review is not None)
        counts = ReviewCounts(rounds=record.rounds, reviews=reviews, runs=record.runs)
    return CrossReviewSummary(
        verdict,
        escalation,
        counts.rounds,
        counts.reviews,
        counts.runs,
        review.blocking if review is not None else (),
        review.minor if review is not None else (),
        tuple(unjudged),
        tuple(record.acceptances),
        visual_meaning=review.visual_meaning if review is not None else (),
        visual_binding=review.visual_binding if review is not None else None,
        pending_escalation=pending_escalation,
        unmapped=review.unmapped if review is not None else (),
    )


def describe_defect(defect: Defect) -> str:
    return (
        f"[{defect.severity}] {defect.code} at {defect.location}: {defect.excerpt!r} - {defect.suggestion}"
        f" (target: {defect.target})"
    )


def _escape_cli_line(text: str) -> str:
    if text.isprintable() and "\\" not in text:
        return text
    return "".join(
        char if char.isprintable() and char != "\\" else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def describe_visual_meaning(binding: VisualBinding, assessment: tuple[VisualAssessment, ...]) -> list[str]:
    results = {item.id: item for item in assessment}
    lines = [
        f"Reviewed final SHA-256: {binding.final_sha256}",
        "Visual meaning evidence: sampled frames only.",
    ]
    for check in binding.checks:
        item = results[check.id]
        result = item.result.replace("_", " ")
        frames = ", ".join(timestamp(moment) for moment in item.frames_ms)
        span = f"{timestamp(check.start_ms)}–{timestamp(check.end_ms)}"
        lines.extend(
            (
                f"Visual meaning — {result} at {span} ({check.id})",
                f"  Scene: {check.scene or 'unknown — no scene repair routed'}",
                f"  Frames: {frames or 'none cited in the needed span'}",
                f"  Seen: {_escape_cli_line(item.seen)}",
                f"  Intended: {_escape_cli_line(check.intended)}",
                f"  Reference: {_escape_cli_line(check.reference)}",
            )
        )
        if item.correction is not None:
            lines.append(f"  Correction: {_escape_cli_line(item.correction)}")
    return lines


def describe_cross_review(summary: CrossReviewSummary, *, detailed: bool) -> list[str]:
    """Format a cross-review summary; minor defects only in the detailed view."""
    if summary.error is not None and summary.repair_error is None:
        return [f"Cross-review: cannot read the review: {summary.error}"]
    escalation = summary.escalation or summary.pending_escalation
    if escalation is not None:
        explanation = ESCALATION_TEXT[escalation]
        if escalation == "cannot_judge":
            if summary.unmapped:
                explanation = "previous visual defects have no verified scene mapping"
            elif any(item.result != "supported" for item in summary.visual_meaning):
                explanation = "visual meaning findings need the owner's decision"
        if summary.repair_error is not None:
            explanation = "the writer could not repair the draft before reaching the retry or run limit"
        if summary.escalation is not None:
            verdict = f"waiting for the owner, {explanation} ({escalation})"
        else:
            verdict = f"{explanation} ({escalation}). Run reel tick to settle the review."
    else:
        verdict = {
            "clear": "clear",
            "blocking": "blocking defects open; the stage runs again",
            "not_reviewed": "not reviewed yet",
            "escalated": "waiting for the owner",
            "frozen": "frozen while the gate is approved",
        }[summary.verdict]
    lines = [
        f"Cross-review: {verdict}",
        f"Review rounds: {summary.rounds}/{MAX_ROUNDS}, reviews: {summary.reviews}/{MAX_REVIEWS}, "
        f"agent runs: {summary.runs}/{MAX_RUNS}",
    ]
    if summary.repair_error is not None:
        lines.append(f"Last repair error: {summary.repair_error}")
        if summary.error is not None:
            lines.append(f"Cannot read the review: {summary.error}")
    lines.extend(f"Blocking defect: {describe_defect(defect)}" for defect in summary.blocking)
    if detailed:
        lines.extend(f"Minor defect: {describe_defect(defect)}" for defect in summary.minor)
        if summary.visual_binding is not None:
            lines.extend(describe_visual_meaning(summary.visual_binding, summary.visual_meaning))
    for entry in summary.unmapped:
        defect = entry.defect
        lines.append(
            f"Unmapped previous defect (still unresolved): [{defect.severity}] "
            f"{_escape_cli_line(defect.code)} at {_escape_cli_line(defect.location)}: {defect.excerpt!r} "
            f"(historical target: {_escape_cli_line(defect.target)})"
        )
        if detailed:
            lines.extend(
                (
                    f"  Previous suggestion: {_escape_cli_line(defect.suggestion)}",
                    f"  Previous review SHA-256: {entry.origin.review_sha256}",
                    f"  Previous media revision (final and evidence): {entry.origin.media_revision}",
                )
            )
    lines.extend(f"Cannot judge: {_escape_cli_line(item)}" for item in summary.cannot_judge)
    for acceptance in summary.accepted:
        for key in acceptance.defects:
            scope = f" at {key.location} (target: {key.target})" if isinstance(key, VideoDefectKey) else ""
            lines.append(f"Accepted by owner: {key.code} {key.excerpt!r}{scope} ({acceptance.reason})")
        if not acceptance.defects:
            lines.append(f"Accepted by owner: {acceptance.escalation} ({acceptance.reason})")
    return lines
