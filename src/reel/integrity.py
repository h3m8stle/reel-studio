"""Verify that an agent stage leaves official artifacts as it found them.

Agent stages read official artifacts by absolute path and Codex runs without a
sandbox (ADR-0002), so the harness checks the artifacts after every agent run
instead of trusting the prompt. The decision uses a snapshot held in memory by
the process that started the agent. The journal on disk only lets the next tick
recover from an interruption, because the agent can reach it too.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from errno import ELOOP, EMFILE, ENFILE, ENOTDIR
from os import O_NOFOLLOW, O_NONBLOCK, O_RDONLY, close, fdopen, fstat, listdir
from os import open as open_fd
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISREG
from tempfile import mkdtemp

from pydantic import ValidationError

from reel.artifacts import (
    artifact_hashes,
    discard_artifacts,
    official_paths,
    open_artifact_nofollow,
    require_no_symlink,
)
from reel.channel import NAME_ADAPTER, ReelError
from reel.pipeline import ResolvedPipeline, Stage, StrictModel, relative_path
from reel.storage import write_atomically


class GuardedArtifact(StrictModel):
    path: str
    # None for the brief, which no stage produces.
    stage: str | None
    media: bool
    # The item of a foreach stage this artifact belongs to; None for a single artifact.
    item: str | None = None


class GuardManifest(StrictModel):
    artifacts: tuple[GuardedArtifact, ...]
    hashes: dict[str, str]


@dataclass(frozen=True)
class FileCopy:
    data: bytes
    mode: int


@dataclass(frozen=True)
class DirectoryCopy:
    entries: dict[str, "ArtifactCopy"]
    mode: int


type ArtifactCopy = FileCopy | DirectoryCopy


@dataclass(frozen=True)
class GuardSnapshot:
    artifacts: tuple[GuardedArtifact, ...]
    hashes: dict[Path, str]
    # Text artifacts only. Media is made again by its command stage (ADR-0012).
    copies: dict[Path, ArtifactCopy]
    manifest: bytes


@dataclass(frozen=True)
class GuardResult:
    changed: tuple[GuardedArtifact, ...]
    journal_altered: bool


class OfficialArtifactsChangedError(ReelError):
    """An agent stage changed official artifacts it was only allowed to read."""

    def __init__(self, agent: str, result: GuardResult) -> None:
        self.changed = result.changed
        sentences = []
        if result.changed:
            paths = ", ".join(artifact.path for artifact in result.changed)
            sentences.append(f"Agent {agent!r} changed official artifacts: {paths}.")
        if result.journal_altered:
            sentences.append(f"Agent {agent!r} changed the artifact guard journal.")
        if any(not artifact.media for artifact in result.changed):
            sentences.append("Text artifacts were restored.")
        if any(artifact.media for artifact in result.changed):
            sentences.append("Stages whose media changed run again.")
        super().__init__(" ".join(sentences))


def item_ids(video: Path, stage: Stage, known: Iterable[str]) -> list[str]:
    """Every item whose official artifacts a foreach stage may hold.

    The items on disk include the ones a changed foreach source retired, whose
    old results the harness keeps (ADR-0009). The recorded items add the ones
    whose directory is gone. An item no one has run yet has nothing to guard:
    its first run replaces whatever an agent put there.
    """
    found = set(known)
    items = video / "artifacts" / stage.id / "items"
    if items.is_dir() and not items.is_symlink():
        for entry in items.iterdir():
            try:
                found.add(NAME_ADAPTER.validate_python(entry.name))
            except ValidationError:
                continue
    return sorted(found)


def guarded_artifacts(
    pipeline: ResolvedPipeline, video: Path, known_items: Mapping[str, Iterable[str]]
) -> tuple[GuardedArtifact, ...]:
    """List what an agent stage may read but not change, as of this moment.

    A foreach stage keeps one set of artifacts per item under `items/<id>/`
    (ADR-0009), so its list depends on the items it has now.
    """
    guarded = [GuardedArtifact(path="brief.md", stage=None, media=False)]
    for stage in pipeline.stages:
        if stage.foreach is None:
            guarded.extend(
                GuardedArtifact(path=path.as_posix(), stage=stage.id, media=stage.produces[name].media)
                for name, path in official_paths(stage).items()
            )
            continue
        for item in item_ids(video, stage, known_items.get(stage.id, ())):
            guarded.extend(
                GuardedArtifact(
                    path=path.as_posix(), stage=stage.id, media=stage.produces[name].media, item=item
                )
                for name, path in official_paths(stage, item).items()
            )
    return tuple(guarded)


def changed_artifacts(before: Mapping[Path, str], after: Mapping[Path, str]) -> tuple[Path, ...]:
    """Return the paths whose hash differs, including ones created or removed."""
    return tuple(sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path)))


def official_hash(video: Path, relative: Path) -> str | None:
    require_no_symlink(video, relative)
    path = video / relative
    return artifact_hashes(path).official if path.exists() else None


def changed_official_artifacts(
    video: Path, relatives: Iterable[Path], before: Mapping[Path, str]
) -> tuple[Path, ...]:
    after = {}
    unreadable = set()
    for relative in relatives:
        try:
            artifact_hash = official_hash(video, relative)
        except ReelError:
            # A symbolic link or special file cannot match what was captured.
            unreadable.add(relative)
            continue
        if artifact_hash is not None:
            after[relative] = artifact_hash
    return tuple(sorted(unreadable.union(changed_artifacts(before, after))))


def read_copy(path: Path, *, root: Path | None = None) -> ArtifactCopy:
    """Pin each directory while reading its children; never follow a replacement link."""
    root = root if root is not None else path.parent
    try:
        return _read_descriptor(open_artifact_nofollow(root, path.relative_to(root)), path.name)
    except OSError as error:
        if error.errno in (EMFILE, ENFILE):
            raise ReelError(f"Cannot copy {path.name!r}: file descriptor limit reached.") from error
        # O_DIRECTORY | O_NOFOLLOW can report ENOTDIR for a linked parent.
        if error.errno not in (ELOOP, ENOTDIR):
            raise
        raise ReelError(
            f"Cannot copy {path.name!r}: invalid directory or symbolic link at {error.filename!r}."
        ) from error


def _read_descriptor(fd: int, name: str) -> ArtifactCopy:
    try:
        info = fstat(fd)
        mode = S_IMODE(info.st_mode)
        if S_ISDIR(info.st_mode):
            entries = {}
            for child in sorted(listdir(fd)):
                child_fd = open_fd(child, O_RDONLY | O_NOFOLLOW | O_NONBLOCK, dir_fd=fd)
                entries[child] = _read_descriptor(child_fd, child)
            return DirectoryCopy(entries, mode)
        if not S_ISREG(info.st_mode):
            raise ReelError(f"Artifact must be a regular file or directory: {name}")
        with fdopen(fd, "rb", closefd=False) as stream:
            return FileCopy(stream.read(), mode)
    finally:
        close(fd)


def write_copy(copy: ArtifactCopy, target: Path) -> None:
    if isinstance(copy, FileCopy):
        target.write_bytes(copy.data)
    else:
        target.mkdir()
        for name, child in copy.entries.items():
            write_copy(child, target / name)
    target.chmod(copy.mode)


def backup_matches(backup: Path, expected_hash: str) -> bool:
    try:
        return artifact_hashes(backup).official == expected_hash
    except (ReelError, OSError):
        return False


def restore_text_artifact(video: Path, relative: Path, copy: ArtifactCopy | None, scratch: Path) -> None:
    """Replace an official artifact with its copy, or remove it if it had none.

    Every step renames within the video, so an interrupted restore leaves either
    the agent's version or the copy, and running it again finishes the job.
    """
    aside = Path(mkdtemp(prefix="restore-", dir=scratch))
    parent = video
    for name in relative.parent.parts:
        parent = parent / name
        # Never write through a link or file put where a parent directory belongs.
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            parent.rename(aside / "parent")
        parent.mkdir(exist_ok=True)
    target = video / relative
    if target.is_symlink() or target.exists():
        if copy is None or (target.is_dir() and not target.is_symlink()):
            target.rename(aside / "previous")
    if copy is None:
        return
    restored = aside / "restored"
    write_copy(copy, restored)
    # Atomic for a file; a directory target was moved aside above.
    restored.replace(target)


@dataclass(frozen=True)
class ArtifactGuard:
    video: Path
    stage_id: str

    @property
    def journal(self) -> Path:
        return self.video / ".staging" / f"guard-{self.stage_id}"

    def capture(self, artifacts: tuple[GuardedArtifact, ...]) -> GuardSnapshot:
        hashes = {}
        copies = {}
        for artifact in artifacts:
            relative = relative_path(artifact.path)
            artifact_hash = official_hash(self.video, relative)
            if artifact_hash is None:
                continue
            hashes[relative] = artifact_hash
            if not artifact.media:
                copies[relative] = read_copy(self.video / relative)
        manifest = GuardManifest(
            artifacts=artifacts, hashes={path.as_posix(): value for path, value in hashes.items()}
        )
        # A single artifact has no item; leaving the field out keeps the journal format of #53.
        single = {index: {"item"} for index, artifact in enumerate(artifacts) if artifact.item is None}
        contents = manifest.model_dump_json(exclude={"artifacts": single})
        snapshot = GuardSnapshot(artifacts, hashes, copies, contents.encode())
        self.write_journal(snapshot)
        return snapshot

    def write_journal(self, snapshot: GuardSnapshot) -> None:
        if self.journal.is_symlink():
            self.journal.unlink()
        self.discard()
        self.journal.mkdir()
        for relative, copy in snapshot.copies.items():
            backup = self.journal / "backup" / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            write_copy(copy, backup)
        # Written last and atomically: recovery uses a journal only once its manifest exists.
        write_atomically(self.journal / "manifest.json", snapshot.manifest, staging=self.journal)

    def journal_matches(self, snapshot: GuardSnapshot) -> bool:
        try:
            if (
                self.journal.is_symlink()
                or (self.journal / "manifest.json").read_bytes() != snapshot.manifest
            ):
                return False
        except OSError:
            return False
        return all(
            backup_matches(self.journal / "backup" / relative, snapshot.hashes[relative])
            for relative in snapshot.copies
        )

    def verify_and_restore(self, snapshot: GuardSnapshot) -> GuardResult:
        """Compare with the in-memory snapshot and put changed text artifacts back."""
        journal_altered = not self.journal_matches(snapshot)
        if journal_altered:
            # Give recovery an honest journal before touching official artifacts.
            self.write_journal(snapshot)
        guarded = {relative_path(artifact.path): artifact for artifact in snapshot.artifacts}
        changed = changed_official_artifacts(self.video, guarded, snapshot.hashes)
        self.restore_text(guarded, changed, snapshot.copies)
        return GuardResult(tuple(guarded[relative] for relative in changed), journal_altered)

    def recover(self) -> tuple[GuardedArtifact, ...]:
        """Restore from the journal an interrupted agent run left behind.

        The agent could reach this journal, so a backup that does not match its
        recorded hash stops recovery instead of being restored.
        """
        if self.journal.is_symlink():
            raise ReelError(f"Cannot recover stage {self.stage_id!r} through a symbolic link.")
        manifest_path = self.journal / "manifest.json"
        if not manifest_path.exists():
            return ()
        try:
            manifest = GuardManifest.model_validate_json(manifest_path.read_bytes())
        except ValidationError as error:
            raise ReelError(f"Invalid artifact guard in {manifest_path}: {error}") from error
        guarded = {relative_path(artifact.path): artifact for artifact in manifest.artifacts}
        before = {relative_path(path): value for path, value in manifest.hashes.items()}
        changed = changed_official_artifacts(self.video, guarded, before)
        copies = {}
        for relative in changed:
            if guarded[relative].media or relative not in before:
                continue
            backup = self.journal / "backup" / relative
            if not backup_matches(backup, before[relative]):
                raise ReelError(
                    f"The guard backup of {relative} does not match its recorded hash. "
                    f"Restore {relative} by hand, then delete {self.journal}."
                )
            copies[relative] = read_copy(backup)
        self.restore_text(guarded, changed, copies)
        return tuple(guarded[relative] for relative in changed)

    def restore_text(
        self,
        guarded: Mapping[Path, GuardedArtifact],
        changed: tuple[Path, ...],
        copies: Mapping[Path, ArtifactCopy],
    ) -> None:
        scratch = self.journal / "scratch"
        if scratch.exists():
            discard_artifacts(scratch)
        scratch.mkdir()
        for relative in changed:
            if not guarded[relative].media:
                restore_text_artifact(self.video, relative, copies.get(relative), scratch)

    def discard(self) -> None:
        if self.journal.exists():
            discard_artifacts(self.journal)
