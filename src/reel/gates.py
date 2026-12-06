from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field

from reel.artifacts import ArtifactHashes, Promotion, inspect_artifacts, snapshot_artifacts
from reel.channel import ReelError
from reel.checks import StageChecks
from reel.pipeline import Stage, StrictModel


class GateRejection(StrictModel):
    revision: str
    note: str


class GateState(StrictModel):
    review_round: int = Field(default=0, ge=0)
    approved_revision: str | None = None
    last_rejection: GateRejection | None = None
    error: str | None = None
    error_revision: str | None = None


@dataclass(frozen=True)
class GateReview:
    id: str
    stage: str
    status: Literal["upcoming", "waiting", "approved", "missing", "blocked"]
    paths: dict[str, Path]
    revision: str | None = None
    note: str | None = None
    error: str | None = None

    @property
    def is_active(self) -> bool:
        return self.status in {"waiting", "missing", "blocked"}


def gate_paths(stage: Stage) -> dict[str, Path]:
    return {name: Path("artifacts", stage.id, artifact.path) for name, artifact in stage.produces.items()}


def missing_gate_outputs(video: Path, paths: dict[str, Path]) -> tuple[Path, ...]:
    missing = []
    for relative in paths.values():
        path = video / relative
        inside_video = (video / component for component in (relative, *relative.parents) if component.parts)
        if any(component.is_symlink() for component in inside_video):
            raise ReelError(f"Gate artifact must not use a symbolic link: {relative}")
        if not path.exists():
            missing.append(relative)
    return tuple(missing)


def review_revision(video: Path, stage: Stage, round_number: int, hashes: dict[str, ArtifactHashes]) -> str:
    artifacts = sorted((name, digest.check) for name, digest in hashes.items())
    payload = dumps([1, video.name, stage.gate, stage.id, round_number, artifacts]).encode()
    return sha256(payload).hexdigest()


def inspect_gate(video: Path, stage: Stage, record: GateState) -> tuple[str | None, tuple[Path, ...]]:
    missing = missing_gate_outputs(video, gate_paths(stage))
    if missing:
        return None, missing
    hashes = inspect_artifacts(Promotion(video, stage.id).destination, stage.produces)
    return review_revision(video, stage, record.review_round, hashes), ()


def review_gate(
    video: Path, stage: Stage, record: GateState, *, complete: bool, reachable: bool, downstream_started: bool
) -> GateReview:
    gate = stage.gate
    if gate is None:
        raise ReelError(f"Stage {stage.id!r} has no gate.")
    paths = {name: video / relative for name, relative in gate_paths(stage).items()}
    note = record.last_rejection.note if record.last_rejection else None
    upcoming = GateReview(gate, stage.id, "upcoming", paths, note=note)
    if record.approved_revision is None and (not complete or not reachable):
        return upcoming
    downstream_error = None
    if record.approved_revision is not None and downstream_started:
        downstream_error = (
            "A later stage has already run. Restore the approved artifacts or start a new video."
        )
    try:
        revision, missing = inspect_gate(video, stage, record)
    except (ReelError, OSError) as error:
        if not reachable:
            return upcoming
        detail = f"{error} {downstream_error}" if downstream_error else str(error)
        return GateReview(gate, stage.id, "blocked", paths, note=note, error=detail)
    if revision is not None and record.approved_revision == revision:
        return GateReview(gate, stage.id, "approved", paths, revision, note)
    if not reachable:
        return upcoming
    missing_detail = f"Missing artifacts: {', '.join(map(str, missing))}" if missing else None
    if downstream_error:
        detail = f"{missing_detail}. {downstream_error}" if missing_detail else downstream_error
        return GateReview(gate, stage.id, "blocked", paths, revision, note, detail)
    if not complete:
        return upcoming
    if missing_detail:
        return GateReview(gate, stage.id, "missing", paths, note=note, error=missing_detail)
    error_message = record.error if record.error_revision == revision else None
    return GateReview(gate, stage.id, "waiting", paths, revision, note, error_message)


def check_reviewed_artifacts(
    video: Path,
    stage: Stage,
    record: GateState,
    revision: str,
    checks: StageChecks,
    lock_fd: int,
    warn: Callable[[str], None],
) -> dict[str, str]:
    official = Promotion(video, stage.id).destination
    with TemporaryDirectory(prefix="review-", dir=video / ".staging") as directory:
        candidate = Path(directory) / "candidate"
        snapshot_artifacts(official, candidate, stage.produces)
        hashes = inspect_artifacts(candidate, stage.produces)
        if revision != review_revision(video, stage, record.review_round, hashes):
            raise ReelError("Artifacts changed before approval checks. Run reel gate show again.")
        checks.run(stage, candidate, hashes, lock_fd, warn)
        current_revision, _ = inspect_gate(video, stage, record)
        if revision != current_revision:
            raise ReelError("Artifacts changed during approval checks. Run reel gate show again.")
        checks.verify_current_passes(stage, hashes)
        return {name: digest.official for name, digest in hashes.items()}
