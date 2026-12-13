from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fcntl import LOCK_EX, LOCK_SH, flock
from hashlib import sha256
from json import loads
from os import close
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, StringConstraints, TypeAdapter, ValidationError, model_validator

from reel.channel import G1Revision, Name, ReelError, channel_path, independent_file, open_directory_nofollow
from reel.pipeline import Config, StrictModel
from reel.stage_environment import require_outside_stage
from reel.storage import write_atomically

Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
MISSING_DRAFT = "No G1 draft found. Copy the blank draft from the Reel README to g1/positioning.yaml."
G1_REVISION_ADAPTER = TypeAdapter(G1Revision)


class Series(StrictModel):
    name: Nonblank
    structure: Nonblank


class EditorialBoundaries(StrictModel):
    allowed: Annotated[list[Nonblank], Field(min_length=1)]
    prohibited: list[Nonblank]
    separate_review: list[Nonblank]


class ResearchSummary(StrictModel):
    scope: Nonblank
    uncertainty: Nonblank


class Monetization(StrictModel):
    goal: Nonblank
    official_source: Nonblank
    checked_on: date
    outstanding_conditions: list[Nonblank]


class Positioning(Config):
    goal: Nonblank
    audience: Nonblank
    niche: Nonblank
    editorial_angle: Nonblank
    viewer_promise: Nonblank
    language: Nonblank
    voice: Nonblank
    formats: Annotated[list[Literal["short", "long"]], Field(min_length=1)]
    priority_platform: Nonblank
    series: Annotated[list[Series], Field(min_length=1)]
    example_topics: Annotated[list[Nonblank], Field(min_length=2)]
    boundaries: EditorialBoundaries
    operating_constraints: Nonblank
    research: ResearchSummary
    depends_on_revenue: bool
    monetization: Monetization | None = None

    @model_validator(mode="after")
    def require_monetization_details(self) -> Self:
        if self.depends_on_revenue and self.monetization is None:
            raise ValueError("monetization is required when depends_on_revenue is true")
        return self


class Approval(StrictModel):
    revision: G1Revision
    approved_by: Nonblank
    approved_at: AwareDatetime


class BoundaryReview(StrictModel):
    id: UUID
    baseline: G1Revision
    target: G1Revision
    videos: dict[UUID, Name]
    absent: dict[UUID, UUID]


class ActiveG1(StrictModel):
    revision: G1Revision
    boundary_review: BoundaryReview | None = None


@dataclass(frozen=True)
class G1Draft:
    contents: bytes
    revision: G1Revision


def read_g1_draft(root: Path) -> G1Draft:
    path = channel_path(root, root / "g1" / "positioning.yaml")
    try:
        contents = path.read_bytes()
    except FileNotFoundError as error:
        raise ReelError(MISSING_DRAFT) from error
    Positioning.parse(contents, path)
    return G1Draft(contents, sha256(contents).hexdigest())


def snapshot_path(root: Path, revision: G1Revision) -> Path:
    try:
        revision = G1_REVISION_ADAPTER.validate_python(revision)
    except ValidationError as error:
        raise ReelError("Invalid G1 revision. Expected a SHA-256 hash.") from error
    directory = channel_path(root, root / "g1" / "revisions")
    return independent_file(directory / f"{revision}.yaml", "G1 snapshot")


def active_revision_path(root: Path) -> Path:
    directory = channel_path(root, root / "g1")
    return independent_file(directory / "active", "Active G1 revision")


def read_active_g1(root: Path) -> ActiveG1 | None:
    path = active_revision_path(root)
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        if contents.startswith(b"{"):
            return ActiveG1.model_validate_json(contents)
        revision = G1_REVISION_ADAPTER.validate_python(contents.decode("ascii").removesuffix("\n"))
        return ActiveG1(revision=revision)
    except (UnicodeDecodeError, ValidationError) as error:
        raise ReelError(
            f"Invalid active G1 revision in {path}. Expected a SHA-256 hash or G1 record."
        ) from error


def read_active_g1_revision(root: Path) -> G1Revision | None:
    active = read_active_g1(root)
    return active.revision if active else None


@contextmanager
def positioning_lock(root: Path, *, exclusive: bool = False) -> Iterator[None]:
    """Order G1 applications against approvals, new videos, and handoff commits."""
    fd = open_directory_nofollow(root, "Channel directory")
    try:
        flock(fd, LOCK_EX if exclusive else LOCK_SH)
        yield
    finally:
        close(fd)


def verify_approval(path: Path, revision: G1Revision) -> None:
    def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ReelError(f"Duplicate key {key!r} in G1 approval {path}.")
            result[key] = value
        return result

    try:
        contents = path.read_bytes()
        approval = Approval.model_validate_json(contents)
        # Scan the schema-validated JSON for duplicate keys Pydantic permits.
        loads(contents, object_pairs_hook=unique_keys)
    except (OSError, ValueError) as error:
        raise ReelError(f"Missing or invalid G1 approval in {path}.") from error
    if approval.revision != revision:
        raise ReelError(f"G1 approval revision does not match {revision}: {path}.")
    if approval.approved_at.utcoffset() != timedelta(0):
        raise ReelError(f"G1 approval approved_at must use UTC (Z or +00:00): {path}.")


def active_g1_revision(root: Path) -> G1Revision:
    revision = read_active_g1_revision(root)
    if revision is None:
        raise ReelError("No active G1 approval. Run reel g1 show and reel g1 approve first.")
    read_approved_positioning(root, revision)
    return revision


def read_approved_positioning(root: Path, revision: G1Revision) -> str:
    positioning = root / "g1"
    snapshot = snapshot_path(root, revision)
    approval_path = channel_path(root, positioning / "approvals" / f"{revision}.json")
    verify_approval(approval_path, revision)
    try:
        contents = snapshot.read_bytes()
    except OSError as error:
        raise ReelError(f"Cannot read the approved G1 snapshot at {snapshot}.") from error
    if sha256(contents).hexdigest() != revision:
        raise ReelError(f"G1 snapshot does not match its approved revision: {snapshot}.")
    Positioning.parse(contents, snapshot)
    return contents.decode("utf-8")


def approve_g1(
    root: Path,
    revision: str,
    owner: str,
    *,
    tightens_from: str | None,
    review_cohort: Callable[[BoundaryReview | None], tuple[dict[UUID, Name], dict[UUID, UUID]]],
) -> BoundaryReview | None:
    require_outside_stage("G1 cannot be approved")
    owner = owner.strip()
    if not owner:
        raise ReelError("The approving owner name must not be blank.")
    if owner.startswith("<") and owner.endswith(">"):
        raise ReelError("Enter the approving owner name without surrounding angle brackets (< and >).")

    positioning = channel_path(root, root / "g1")
    with positioning_lock(root, exclusive=True):
        draft = read_g1_draft(root)
        if draft.revision != revision:
            raise ReelError("G1 draft does not match the requested revision. Run reel g1 show again.")

        active_path = active_revision_path(root)
        active = read_active_g1(root)
        previous_review = active.boundary_review if active else None
        review = previous_review
        if tightens_from is not None:
            if active is None or active.revision != tightens_from:
                raise ReelError(
                    "The tightening baseline does not match the active G1. Run reel g1 show again."
                )
            if revision == active.revision:
                raise ReelError("A tightening must apply a different G1 revision.")
        snapshot = snapshot_path(root, revision)
        approval_path = channel_path(root, positioning / "approvals" / f"{revision}.json")
        has_snapshot = snapshot.exists()
        has_approval = approval_path.exists()
        if has_snapshot and snapshot.read_bytes() != draft.contents:
            raise ReelError(f"G1 snapshot has been modified: {snapshot}.")
        if has_approval:
            verify_approval(approval_path, revision)
        snapshot.parent.mkdir(exist_ok=True)
        approval_path.parent.mkdir(exist_ok=True)
        if tightens_from is not None:
            videos, absent = review_cohort(previous_review)
            review = BoundaryReview(
                id=uuid4(), baseline=tightens_from, target=revision, videos=videos, absent=absent
            )
        if not has_snapshot:
            write_atomically(snapshot, draft.contents)
        if not has_approval:
            approval = Approval(revision=revision, approved_by=owner, approved_at=datetime.now(UTC))
            write_atomically(approval_path, (approval.model_dump_json(indent=2) + "\n").encode("utf-8"))
        if review is None:
            contents = revision
        else:
            contents = ActiveG1(revision=revision, boundary_review=review).model_dump_json(indent=2)
        write_atomically(active_path, (contents + "\n").encode("utf-8"))
        return review if tightens_from is not None else None
