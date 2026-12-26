from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from os import fdopen, fstat
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import Literal
from unicodedata import category

from pydantic import Field

from reel.artifacts import (
    ArtifactHashes,
    Promotion,
    inspect_artifacts,
    missing_artifacts,
    official_paths,
    open_artifact_nofollow,
    promoted_hashes,
    snapshot_artifacts,
)
from reel.channel import Name, ReelError, Sha256Hex, StagePrerequisiteError
from reel.checks import BlockingCheckError, StageChecks
from reel.cross_review import AcceptedDefectKey, CrossReviewState, CrossReviewSummary
from reel.fingerprint import digest_payload
from reel.pipeline import Stage, StrictModel
from reel.playback import PlaybackReview


class GateRejection(StrictModel):
    revision: str
    note: str
    g1_generation: int = Field(default=0, ge=0)


@dataclass(frozen=True)
class ReviewRecord:
    """What a reviewed gate's revision holds besides its artifacts (ADR-0017)."""

    # Hash of the last promoted review file, or None if no review was promoted.
    file: str | None
    accepted: tuple[AcceptedDefectKey, ...] = ()
    media: str | None = None


class GateApproval(StrictModel):
    revision: str
    review_round: int = Field(ge=0)
    g1_generation: int = Field(default=0, ge=0)
    items: list[Name] | None = None
    output: Sha256Hex | None = None
    legacy_review: ReviewRecord | None = None


class GateState(StrictModel):
    review_round: int = Field(default=0, ge=0)
    g1_generation: int = Field(default=0, ge=0)
    approved_revision: str | None = None
    approved_items: list[Name] | None = None
    approved_output: Sha256Hex | None = None
    approval_history: list[GateApproval] = Field(default_factory=list)
    last_rejection: GateRejection | None = None
    rejection_pending: bool = False
    rejected_items: dict[Name, str] = Field(default_factory=dict)
    error: str | None = None
    error_revision: str | None = None
    # Present only for gates whose stage has a review stage, so schema_version stays 1.
    cross_review: CrossReviewState | None = None

    def archive_approval(self, *, legacy_review: ReviewRecord | None = None) -> None:
        if self.approved_revision is not None:
            self.approval_history.append(
                GateApproval(
                    revision=self.approved_revision,
                    review_round=self.review_round,
                    g1_generation=self.g1_generation,
                    items=self.approved_items,
                    output=self.approved_output,
                    legacy_review=legacy_review,
                )
            )
        self.approved_revision = None
        self.approved_items = None
        self.approved_output = None

    def reopen_for_positioning(self, *, legacy_review: ReviewRecord | None) -> None:
        self.archive_approval(legacy_review=legacy_review)
        self.error = self.error_revision = None
        self.g1_generation += 1

    @property
    def has_recorded_approval(self) -> bool:
        return self.approved_revision is not None or bool(self.approval_history)

    @property
    def awaiting_positioning_approval(self) -> bool:
        return self.g1_generation > 0 and self.approved_revision is None

    def active_rejection_note(self) -> str | None:
        if self.approved_revision is not None or self.last_rejection is None:
            return None
        if self.approval_history and self.approval_history[-1].review_round == self.review_round:
            return None
        return self.last_rejection.note


@dataclass(frozen=True)
class GateReview:
    id: str
    stage: str
    status: Literal["upcoming", "waiting", "approved", "missing", "blocked"]
    paths: dict[str, Path]
    revision: str | None = None
    note: str | None = None
    error: str | None = None
    cross_review: CrossReviewSummary | None = None
    # The gate can be rejected, but the cycle did not make an approvable revision.
    nothing_to_approve: bool = False
    artifact_hashes: dict[str, ArtifactHashes] = field(default_factory=dict)
    playback: PlaybackReview | None = None
    playback_error: str | None = None
    # A text-cap offer also binds the new reviewer inputs. Artifact checks and
    # rejection recovery still use the underlying revision of the saved files.
    unreviewed_text_cap_revision: str | None = None

    @property
    def is_active(self) -> bool:
        return self.status in {"waiting", "missing", "blocked"}


def gate_text_artifacts(root: Path, review: GateReview, *, full_content: bool = False) -> dict[str, str]:
    """Read verified Markdown and plain text or report why an artifact cannot be shown."""
    previews = {}
    limit = 32 * 1024
    for name, digest in review.artifact_hashes.items():
        path = review.paths[name]
        if digest.kind != "file" or path.suffix.lower() not in {".md", ".txt"}:
            continue
        try:
            descriptor = open_artifact_nofollow(root, path.relative_to(root))
            with fdopen(descriptor, "rb") as stream:
                info = fstat(stream.fileno())
                if not S_ISREG(info.st_mode) or info.st_nlink != 1:
                    previews[name] = "[Cannot show artifact. Gated text must be an independent file.]"
                    continue
                data = stream.read() if full_content else stream.read(limit + 1)
        except FileNotFoundError:
            previews[name] = "[Artifact disappeared while reading the gate. Run reel gate show again.]"
            continue
        except OSError as error:
            previews[name] = f"[Cannot show artifact: {error.strerror or type(error).__name__}.]"
            continue
        if not full_content and len(data) > limit:
            previews[name] = "[Artifact exceeds 32 KiB. Run reel gate show with --full-content.]"
            continue
        if sha256(data).hexdigest() != digest.official:
            previews[name] = "[Artifact changed while reading the gate. Run reel gate show again.]"
            continue
        content = data.decode("utf-8", errors="backslashreplace")
        previews[name] = "".join(
            char
            if char.isprintable() or char in "\n\t" or category(char) == "Zs"
            else char.encode("unicode_escape").decode("ascii")
            for char in content
        )
    return previews


def _revision_artifacts(stage: Stage, hashes: dict[str, ArtifactHashes]) -> list[tuple[str, str]]:
    return sorted(
        (name, digest.check) for name, digest in hashes.items() if not stage.produces[name].diagnostic
    )


def approval_output_digest(stage: Stage, fingerprint: str | None, hashes: dict[str, ArtifactHashes]) -> str:
    """Bind the approved output to the successful execution that produced it."""
    return digest_payload([fingerprint, _revision_artifacts(stage, hashes)])


def gate_revision_digest(fields: list[object], g1_generation: int) -> str:
    # Unswitched gates retain their existing revisions.
    if g1_generation:
        fields.append(g1_generation)
    return digest_payload(fields)


def review_revision(
    video: Path,
    stage: Stage,
    round_number: int,
    hashes: dict[str, ArtifactHashes],
    reviewed: ReviewRecord | None = None,
    *,
    g1_generation: int = 0,
) -> str:
    fields: list[object] = [
        1,
        video.name,
        stage.gate,
        stage.id,
        round_number,
        _revision_artifacts(stage, hashes),
    ]
    if stage.review is not None:
        # Only gates with a reviewer, so existing approvals keep their revision.
        file = reviewed.file if reviewed is not None else None
        accepted = sorted(key.as_list() for key in reviewed.accepted) if reviewed is not None else []
        fields.append([file, accepted])
        if isinstance(stage.review, list):
            fields.append(reviewed.media if reviewed else None)
    return gate_revision_digest(fields, g1_generation)


def empty_revision(
    video: Path, stage: Stage, round_number: int, reviewed: ReviewRecord | None, g1_generation: int
) -> str:
    """The revision of a gate that has no artifacts to show."""
    return review_revision(video, stage, round_number, {}, reviewed, g1_generation=g1_generation)


def rejected_without_artifacts(
    video: Path, stage: Stage, gate: GateState, reviewed: ReviewRecord | None
) -> bool:
    """Whether the owner's pending rejection was of a gate with nothing to approve."""
    rejection = gate.last_rejection
    return rejection is not None and rejection.revision == empty_revision(
        video, stage, gate.review_round - 1, reviewed, rejection.g1_generation
    )


def inspect_gate(
    video: Path, stage: Stage, record: GateState, reviewed: ReviewRecord | None = None
) -> tuple[str | None, tuple[Path, ...], dict[str, ArtifactHashes]]:
    missing = missing_artifacts(video, official_paths(stage).values())
    if missing:
        return None, missing, {}
    hashes = inspect_artifacts(Promotion(video, stage.id).destination, stage.produces)
    revision = review_revision(
        video, stage, record.review_round, hashes, reviewed, g1_generation=record.g1_generation
    )
    return revision, (), hashes


def restored_approval_artifacts(
    video: Path,
    stage: Stage,
    record: GateState,
    fingerprint: str,
    produced: dict[str, str],
) -> dict[str, ArtifactHashes] | None:
    """Verify restored output without turning an archived approval into a current one."""
    if (
        not record.awaiting_positioning_approval
        or not record.approval_history
        or record.rejection_pending
        or (record.cross_review is not None and record.cross_review.round_pending)
    ):
        return None
    approval = record.approval_history[-1]
    if approval.review_round != record.review_round:
        return None  # Do not recover output from before a rejection.
    if missing_artifacts(video, official_paths(stage).values()):
        return None
    hashes = inspect_artifacts(Promotion(video, stage.id).destination, stage.produces)
    if promoted_hashes(stage, hashes) != produced:
        return None
    if approval.output is not None:
        return hashes if approval_output_digest(stage, fingerprint, hashes) == approval.output else None
    # Older active approvals only recorded the full gate revision.
    restored = review_revision(
        video,
        stage,
        approval.review_round,
        hashes,
        approval.legacy_review,
        g1_generation=approval.g1_generation,
    )
    return hashes if restored == approval.revision else None


def snapshot_rejected_artifacts(
    video: Path, stage: Stage, gate: GateState, previous: Path, reviewed: ReviewRecord | None = None
) -> GateRejection:
    rejection = gate.last_rejection
    if rejection is None:
        raise ReelError(f"Gate {stage.gate!r} is missing its pending rejection record.")
    official = Promotion(video, stage.id).destination
    message = (
        f"Restore the artifacts for rejected gate {stage.gate!r} revision {rejection.revision}. "
        "If the pack's output declaration changed, restore the previous declaration too."
    )
    try:
        if missing_artifacts(video, official_paths(stage).values()):
            raise ReelError("A rejected artifact is missing.")
        snapshot_artifacts(official, previous, stage.produces)
        hashes = inspect_artifacts(previous, stage.produces)
    except (ReelError, OSError) as error:
        raise StagePrerequisiteError(f"{message} {error}") from error
    previous_revision = review_revision(
        video, stage, gate.review_round - 1, hashes, reviewed, g1_generation=rejection.g1_generation
    )
    if previous_revision != rejection.revision:
        raise StagePrerequisiteError(f"{message} The retained artifacts differ from the rejected revision.")
    return rejection


def review_gate(
    video: Path,
    stage: Stage,
    record: GateState,
    *,
    complete: bool,
    reachable: bool,
    downstream_started: bool,
    current: bool = True,
    reviewed: ReviewRecord | None = None,
    approval_block: str | None = None,
) -> GateReview:
    """Review a stage's gate, including escalations that only permit rejection."""
    gate = stage.gate
    if gate is None:
        raise ReelError(f"Stage {stage.id!r} has no gate.")
    relatives = official_paths(stage)
    paths = {name: video / relative for name, relative in relatives.items()}
    note = record.last_rejection.note if record.last_rejection else None
    upcoming = GateReview(gate, stage.id, "upcoming", paths, note=note)
    if approval_block is not None and reachable:
        return GateReview(
            gate,
            stage.id,
            "waiting",
            paths,
            empty_revision(video, stage, record.review_round, reviewed, record.g1_generation),
            note,
            f"{approval_block}, so there is nothing to approve. "
            "Reject the gate with a note to start a new cycle.",
            nothing_to_approve=True,
        )
    downstream_error = None
    if record.has_recorded_approval and downstream_started:
        downstream_error = (
            "A later stage has already run. Restore the approved artifacts or start a new video."
        )
    pending = record.approved_revision is None and (not complete or not reachable)
    protect_text = downstream_error is not None and not stage.produces_media
    if pending and not (reachable and current and protect_text):
        return upcoming
    try:
        if pending:
            # A pending review still protects retained text, but needs no artifact hashes yet.
            revision = None
            missing = missing_artifacts(video, relatives.values())
            hashes: dict[str, ArtifactHashes] = {}
        else:
            revision, missing, hashes = inspect_gate(video, stage, record, reviewed)
    except (ReelError, OSError) as error:
        if not reachable:
            return upcoming
        detail = f"{error} {downstream_error}" if downstream_error else str(error)
        return GateReview(gate, stage.id, "blocked", paths, note=note, error=detail)
    if not current:
        return upcoming
    if revision is not None and record.approved_revision == revision:
        return GateReview(gate, stage.id, "approved", paths, revision, note, artifact_hashes=hashes)
    if not reachable:
        return upcoming
    missing_detail = f"Missing artifacts: {', '.join(map(str, missing))}" if missing else None
    if missing_detail and protect_text:
        return GateReview(
            gate, stage.id, "blocked", paths, revision, note, f"{missing_detail}. {downstream_error}"
        )
    if not complete:
        return upcoming
    if missing_detail:
        return GateReview(gate, stage.id, "missing", paths, note=note, error=missing_detail)
    error_message = record.error if record.error_revision == revision else None
    return GateReview(gate, stage.id, "waiting", paths, revision, note, error_message, artifact_hashes=hashes)


def check_reviewed_artifacts(
    video: Path,
    stage: Stage,
    record: GateState,
    revision: str,
    checks: StageChecks,
    lock_fd: int,
    warn: Callable[[str], None],
    reviewed: ReviewRecord | None = None,
) -> dict[str, ArtifactHashes]:
    official = Promotion(video, stage.id).destination
    with TemporaryDirectory(prefix="review-", dir=video / ".staging") as directory:
        candidate = Path(directory) / "candidate"
        snapshot_artifacts(official, candidate, stage.produces)
        hashes = inspect_artifacts(candidate, stage.produces)
        candidate_revision = review_revision(
            video, stage, record.review_round, hashes, reviewed, g1_generation=record.g1_generation
        )
        if revision != candidate_revision:
            raise ReelError("Artifacts changed before approval checks. Run reel gate show again.")
        checks.run(stage, candidate, hashes, lock_fd, warn)
        current_revision, _, current_hashes = inspect_gate(video, stage, record, reviewed)
        if revision != current_revision or hashes != current_hashes:
            raise ReelError("Artifacts changed during approval checks. Run reel gate show again.")
        checks.verify_current_passes(stage, hashes)
        return hashes


def reviewed_item_hashes(stage: Stage, hashes: dict[str, ArtifactHashes]) -> dict[str, ArtifactHashes]:
    return {
        name: replace(value, check=digest_payload([Path(stage.produces[name].path).as_posix(), value.check]))
        for name, value in hashes.items()
    }


def item_review_digest(hashes: dict[str, ArtifactHashes]) -> str:
    return digest_payload(sorted((name, value.check) for name, value in hashes.items()))


def collection_revision(video: Path, stage: Stage, gate: GateState | None, items: dict[str, str]) -> str:
    fields: list[object] = [
        1,
        video.name,
        stage.gate,
        stage.id,
        gate.review_round if gate else 0,
        list(items.items()),
    ]
    return gate_revision_digest(fields, gate.g1_generation if gate else 0)


def foreach_gate(
    video: Path,
    stage: Stage,
    gate: GateState | None,
    items: dict[str, dict[str, ArtifactHashes]],
    *,
    ready: bool,
    reachable: bool = True,
) -> GateReview | None:
    if stage.gate is None:
        return None
    paths = {
        f"{item}.{name}": video / path for item in items for name, path in official_paths(stage, item).items()
    }
    note = gate.last_rejection.note if gate and gate.last_rejection else None
    if not ready or (not reachable and (gate is None or gate.approved_revision is None)):
        return GateReview(stage.gate, stage.id, "upcoming", paths, note=note)
    revision = collection_revision(
        video,
        stage,
        gate,
        {item: item_review_digest(reviewed_item_hashes(stage, hashes)) for item, hashes in items.items()},
    )
    artifact_hashes = {
        f"{item}.{name}": digest for item, hashes in items.items() for name, digest in hashes.items()
    }
    if gate and gate.approved_revision == revision:
        return GateReview(
            stage.gate, stage.id, "approved", paths, revision, note, artifact_hashes=artifact_hashes
        )
    if not reachable:
        return GateReview(stage.gate, stage.id, "upcoming", paths, note=note)
    error = gate.error if gate and gate.error_revision == revision else None
    return GateReview(
        stage.gate, stage.id, "waiting", paths, revision, note, error, artifact_hashes=artifact_hashes
    )


def snapshot_rejected_item(stage: Stage, promotion: Promotion, gate: GateState, previous_dir: Path) -> str:
    """Copy a rejected item's retained artifacts for its rerun and return the owner's note."""
    if promotion.item is None or gate.last_rejection is None:
        raise StagePrerequisiteError(f"Missing rejection record for {stage.id!r}.")
    try:
        promotion.validate_paths()
        snapshot_artifacts(promotion.destination, previous_dir, stage.produces)
        hashes = inspect_artifacts(previous_dir, stage.produces)
        if item_review_digest(hashes) != gate.rejected_items[promotion.item]:
            raise ReelError("Retained artifacts differ from the rejected revision.")
    except (ReelError, OSError) as error:
        raise StagePrerequisiteError(
            f"Restore artifacts for {stage.id}[{promotion.item}] before retrying. {error}"
        ) from error
    return gate.last_rejection.note


def verify_reviewed_items(
    video: Path,
    stage: Stage,
    hashes: dict[str, dict[str, ArtifactHashes]],
    checks: StageChecks,
    lock_fd: int,
    warn: Callable[[str], None],
) -> None:
    for item, expected in hashes.items():
        label = f"{stage.id}[{item}]"
        scoped = replace(checks, scope=f"{label}:")
        try:
            scoped.verify_current_passes(stage, expected)
        except ReelError:
            try:
                with TemporaryDirectory(prefix="review-", dir=video / ".staging") as directory:
                    candidate = Path(directory) / "candidate"
                    snapshot_artifacts(
                        Promotion(video, stage.id, item).destination, candidate, stage.produces
                    )
                    if expected != inspect_artifacts(candidate, stage.produces):
                        raise ReelError("Artifacts changed before approval checks. Run reel gate show again.")
                    scoped.run(stage, candidate, expected, lock_fd, warn)
            except BlockingCheckError as error:
                raise BlockingCheckError(f"{label}: {error.summary}", [f"{label}: {error}"]) from error
            except (ReelError, OSError) as error:
                raise ReelError(f"{label}: {error}") from error
