from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fcntl import LOCK_EX, flock
from hashlib import sha256
from json import loads
from os import O_DIRECTORY, O_RDONLY, close, environ
from os import open as open_fd
from pathlib import Path
from stat import S_ISREG
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, StringConstraints, TypeAdapter, ValidationError, model_validator

from reel.channel import G1Revision, ReelError
from reel.pipeline import Config, StrictModel
from reel.storage import write_atomically

Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
IN_STAGE_ENV = "REEL_IN_STAGE"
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


@dataclass(frozen=True)
class G1Draft:
    contents: bytes
    revision: str


def read_g1_draft(root: Path) -> G1Draft:
    path = channel_path(root, root / "g1" / "positioning.yaml")
    try:
        contents = path.read_bytes()
    except FileNotFoundError as error:
        raise ReelError(MISSING_DRAFT) from error
    Positioning.parse(contents, path)
    return G1Draft(contents, sha256(contents).hexdigest())


def channel_path(root: Path, path: Path) -> Path:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as error:
        raise ReelError(f"Cannot resolve channel path {path}.") from error
    if not resolved.is_relative_to(root.resolve()):
        raise ReelError(f"Path points outside the channel: {path}.")
    return resolved


def independent_file(path: Path, description: str) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ReelError(f"{description} must be an independent file: {path}.")
    return path


def snapshot_path(root: Path, revision: str) -> Path:
    directory = channel_path(root, root / "g1" / "revisions")
    return independent_file(directory / f"{revision}.yaml", "G1 snapshot")


def active_revision_path(root: Path) -> Path:
    directory = channel_path(root, root / "g1")
    return independent_file(directory / "active", "Active G1 revision")


def read_active_g1_revision(root: Path) -> str | None:
    path = active_revision_path(root)
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        return G1_REVISION_ADAPTER.validate_python(contents.decode("ascii").removesuffix("\n"))
    except (UnicodeDecodeError, ValidationError) as error:
        raise ReelError(f"Invalid active G1 revision in {path}. Expected a SHA-256 hash.") from error


def verify_approval(path: Path, revision: str) -> None:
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


def active_g1_revision(root: Path) -> str:
    revision = read_active_g1_revision(root)
    if revision is None:
        raise ReelError("No active G1 approval. Run reel g1 show and reel g1 approve first.")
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
    return revision


def approve_g1(root: Path, revision: str, owner: str) -> None:
    if environ.get(IN_STAGE_ENV) == "1":
        raise ReelError("G1 cannot be approved from inside a Reel stage.")
    owner = owner.strip()
    if not owner:
        raise ReelError("The approving owner name must not be blank.")

    positioning = channel_path(root, root / "g1")
    # Lock the directory so concurrent approvals cannot replace each other's records.
    try:
        lock = open_fd(positioning, O_RDONLY | O_DIRECTORY)
    except FileNotFoundError as error:
        raise ReelError(MISSING_DRAFT) from error
    try:
        flock(lock, LOCK_EX)
        draft = read_g1_draft(root)
        if draft.revision != revision:
            raise ReelError("G1 draft does not match the requested revision. Run reel g1 show again.")

        active_path = active_revision_path(root)
        snapshot = snapshot_path(root, revision)
        approval_path = channel_path(root, positioning / "approvals" / f"{revision}.json")
        snapshot.parent.mkdir(exist_ok=True)
        approval_path.parent.mkdir(exist_ok=True)
        if snapshot.exists():
            if snapshot.read_bytes() != draft.contents:
                raise ReelError(f"G1 snapshot has been modified: {snapshot}.")
        else:
            write_atomically(snapshot, draft.contents)
        if approval_path.exists():
            verify_approval(approval_path, revision)
        else:
            approval = Approval(revision=revision, approved_by=owner, approved_at=datetime.now(UTC))
            write_atomically(approval_path, (approval.model_dump_json(indent=2) + "\n").encode("utf-8"))
        write_atomically(active_path, (revision + "\n").encode("ascii"))
    finally:
        close(lock)
