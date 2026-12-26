from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import file_digest, sha256
from json import dumps
from os import O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK, O_RDONLY, close
from os import open as open_fd
from pathlib import Path
from shutil import copy2, copytree, rmtree
from stat import S_IMODE, S_IRWXU
from typing import Literal
from unicodedata import normalize

from reel.channel import ReelError
from reel.pipeline import Artifact, Stage


@dataclass(frozen=True)
class ArtifactHashes:
    kind: Literal["file", "directory"]
    official: str
    check: str


def artifact_hashes(path: Path) -> ArtifactHashes:
    if path.is_symlink():
        raise ReelError(f"Staged artifact contains a symbolic link: {path.name}")
    mode = S_IMODE(path.stat().st_mode)
    if path.is_file():
        with path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        return ArtifactHashes("file", digest, sha256(f"file:{mode}:{digest}".encode()).hexdigest())
    if not path.is_dir():
        raise ReelError(f"Staged artifact must be a regular file or directory: {path.name}")
    children = [(child.name, artifact_hashes(child)) for child in sorted(path.iterdir())]
    official = dumps([(name, hashes.kind, hashes.official) for name, hashes in children]).encode()
    check = dumps([(name, hashes.check) for name, hashes in children]).encode()
    return ArtifactHashes(
        "directory",
        sha256(official).hexdigest(),
        sha256(f"directory:{mode}:".encode() + check).hexdigest(),
    )


def official_paths(stage: Stage, item: str | None = None) -> dict[str, Path]:
    directory = Path("artifacts", stage.id)
    if item is not None:
        directory = directory / "items" / item
    return {name: directory / artifact.path for name, artifact in stage.produces.items()}


def require_no_symlink(video: Path, relative: Path) -> None:
    inside_video = (video / part for part in (relative, *relative.parents) if part.parts)
    if any(path.is_symlink() for path in inside_video):
        raise ReelError(f"Official artifact must not use a symbolic link: {relative}")


def open_artifact_nofollow(root: Path, relative: Path) -> int:
    """Open a validated artifact path without following links in any component."""
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ReelError(f"Invalid relative artifact path: {relative}")
    with ExitStack() as parents:
        directory = open_fd(root, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        parents.callback(close, directory)
        for part in relative.parts[:-1]:
            directory = open_fd(part, O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=directory)
            parents.callback(close, directory)
        return open_fd(relative.name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK, dir_fd=directory)


def missing_artifacts(video: Path, relatives: Iterable[Path]) -> tuple[Path, ...]:
    missing = []
    for relative in relatives:
        require_no_symlink(video, relative)
        if not (video / relative).exists():
            missing.append(relative)
    return tuple(missing)


def staged_paths(directory: Path, artifacts: dict[str, Artifact]) -> dict[str, Path]:
    if directory.is_symlink():
        raise ReelError("Staging directory must not use a symbolic link.")
    resolved = directory.resolve()
    paths = {}
    for name, artifact in artifacts.items():
        path = directory / artifact.path
        if not path.exists():
            raise ReelError(f"Missing artifact {name!r}: {artifact.path}")
        if path.resolve() != resolved / artifact.path:
            raise ReelError(f"Staged artifact {name!r} must not use a symbolic link.")
        paths[name] = path
    return paths


def snapshot_artifacts(work: Path, candidate: Path, artifacts: dict[str, Artifact]) -> None:
    candidate.mkdir()
    for name, source in staged_paths(work, artifacts).items():
        target = candidate / artifacts[name].path
        target.parent.mkdir(parents=True, exist_ok=True)
        # A command's descendants may still hold writable handles to the source.
        if source.is_dir():
            copytree(source, target, symlinks=True)
        else:
            copy2(source, target, follow_symlinks=False)


def inspect_artifacts(directory: Path, artifacts: dict[str, Artifact]) -> dict[str, ArtifactHashes]:
    hashes = {}
    for name, path in staged_paths(directory, artifacts).items():
        content = artifact_hashes(path)
        payload = dumps([Path(artifacts[name].path).as_posix(), content.check]).encode()
        hashes[name] = ArtifactHashes(content.kind, content.official, sha256(payload).hexdigest())
    return hashes


def promoted_hashes(stage: Stage, hashes: dict[str, ArtifactHashes]) -> dict[str, str]:
    # Diagnostics lack a gate revision to protect their type, path and permissions.
    return {
        name: value.check if stage.produces[name].diagnostic else value.official
        for name, value in hashes.items()
    }


def verify_staged_artifacts(
    directory: Path, artifacts: dict[str, Artifact], expected: dict[str, ArtifactHashes]
) -> None:
    actual = inspect_artifacts(directory, artifacts)
    changed = [name for name in expected if expected[name] != actual[name]]
    if changed:
        raise ReelError(f"{', '.join(changed)}.")

    # Parents spelled differently may be the same directory on macOS. Group by
    # filesystem identity and compare the actual entries, including their names.
    children: dict[tuple[int, int], tuple[Path, set[tuple[str, int, int]]]] = {}
    for artifact in artifacts.values():
        path = directory / artifact.path
        while path != directory:
            parent = path.parent.stat()
            _, entries = children.setdefault((parent.st_dev, parent.st_ino), (path.parent, set()))
            entries.add(entry_identity(path))
            path = path.parent
    for parent_path, expected_entries in children.values():
        seen = set()
        for path in parent_path.iterdir():
            identity = entry_identity(path)
            if identity not in expected_entries or identity in seen:
                raise ReelError(f"unexpected {path.name}.")
            seen.add(identity)
        # An entry can disappear after its identity was read above.
        if seen != expected_entries:
            raise ReelError("an expected entry disappeared.")


def entry_identity(path: Path) -> tuple[str, int, int]:
    entry = path.lstat()
    return normalize("NFD", path.name.casefold()), entry.st_dev, entry.st_ino


@dataclass(frozen=True)
class Promotion:
    video: Path
    stage_id: str
    item: str | None = None

    @property
    def destination(self) -> Path:
        directory = self.video / "artifacts" / self.stage_id
        return directory if self.item is None else directory / "items" / self.item

    @property
    def journal(self) -> Path:
        directory = self.video / ".staging"
        if self.item is not None:
            return directory / "item-promotions" / self.stage_id / self.item
        return directory / f"promotion-{self.stage_id}"

    @property
    def label(self) -> str:
        return f"stage {self.stage_id!r}" + ("" if self.item is None else f" item {self.item!r}")

    def validate_paths(self) -> None:
        for path in (self.destination, self.journal):
            missing_artifacts(self.video, (path.relative_to(self.video),))

    def install(self, directory: Path) -> None:
        destination = self.destination
        try:
            self.validate_paths()
        except ReelError as error:
            raise ReelError(f"Official directory for {self.label} must not use a symbolic link.") from error
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.journal.mkdir(parents=True)
        candidate = self.journal / "candidate"
        directory.rename(candidate)
        # Until this marker exists, no official files have been moved.
        (self.journal / "ready").touch()
        if destination.exists():
            destination.rename(self.journal / "previous")
        candidate.rename(destination)

    def recover(self, *, committed: bool) -> None:
        paths = (self.journal, self.destination)
        if not any(path.exists() or path.is_symlink() for path in paths):
            # Most items have nothing to recover; skip checking every path of each.
            return
        try:
            self.validate_paths()
        except ReelError as error:
            raise ReelError(f"Cannot recover {self.label} through a symbolic link.") from error
        if not self.journal.exists():
            return
        destination = self.destination
        ready = self.journal / "ready"
        if ready.exists() and not committed:
            candidate = self.journal / "candidate"
            previous = self.journal / "previous"
            if not candidate.exists() and destination.exists():
                destination.rename(candidate)
            if previous.exists():
                previous.rename(destination)
        # Once recovery is complete, interruption during cleanup cannot undo it.
        ready.unlink(missing_ok=True)
        discard_artifacts(self.journal)


def discard_artifacts(directory: Path) -> None:
    try:
        rmtree(directory)
    except PermissionError:
        # Retired snapshots can contain read-only directories. Repair their
        # permissions only after the journal can no longer be rolled back.
        make_directories_writable(directory)
        rmtree(directory)


def make_directories_writable(directory: Path) -> None:
    directory.chmod(S_IMODE(directory.stat().st_mode) | S_IRWXU)
    for child in directory.iterdir():
        if not child.is_symlink() and child.is_dir():
            make_directories_writable(child)
