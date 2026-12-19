from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from difflib import unified_diff
from fcntl import LOCK_EX, flock
from hashlib import file_digest, sha256
from importlib.resources import as_file, files
from importlib.resources.abc import Traversable
from io import BufferedReader
from json import dumps
from os import O_NOFOLLOW, O_NONBLOCK, O_RDONLY, chmod, close, fdopen, fstat, readlink
from os import open as open_fd
from pathlib import Path
from shutil import copyfile, copytree
from stat import S_IFMT, S_ISDIR, S_ISLNK, S_ISREG
from tempfile import TemporaryDirectory
from typing import Literal
from unicodedata import normalize

from pydantic import TypeAdapter, ValidationError

from reel.artifacts import discard_artifacts
from reel.channel import (
    ReelError,
    Sha256Hex,
    channel_path,
    independent_file,
    open_directory_nofollow,
    validate_name,
)
from reel.pipeline import (
    load_pack,
    pack_checks,
    resolve_pack_dependencies,
    resolve_pipeline,
    validate_pack_checks,
)
from reel.stage_environment import require_outside_stage
from reel.storage import write_atomically
from reel.video import hold_pack_video_locks

IGNORED_DIRS = frozenset({"__pycache__"})
IGNORED_FILES = frozenset({".DS_Store"})
PACK_DIGEST_ADAPTER = TypeAdapter(Sha256Hex)
ENTRY_TAG = {"file": "f", "executable": "x", "symlink": "l", "special": "s"}
FILE_MODE = {"file": "100644", "executable": "100755"}
SWAP_PREFIX = ".swap-"


@dataclass(frozen=True)
class PackEntry:
    kind: Literal["file", "executable", "symlink", "special"]
    value: str


@dataclass(frozen=True)
class PackUpdateResult:
    outcome: Literal["up_to_date", "baseline_recorded", "kit_unchanged_local_edits", "updated", "conflict"]
    diff: str = ""


def ensure_outside_stage() -> None:
    require_outside_stage("Packs cannot be added or updated")


def kit_packs_dir() -> Traversable | Path:
    return files("reel").joinpath("packs")


@contextmanager
def open_kit_pack(pack: str) -> Iterator[Path]:
    validate_name(pack, "pack")
    packs = kit_packs_dir()
    if isinstance(packs, Path):
        source = packs / pack
        if source.is_symlink() or not source.is_dir():
            raise ReelError(f"Pack {pack!r} does not ship with the kit.")
        yield source
        return
    resource = packs.joinpath(pack)
    if not resource.is_dir():
        raise ReelError(f"Pack {pack!r} does not ship with the kit.")
    with as_file(resource) as source:
        if source.is_symlink() or not source.is_dir():
            raise ReelError(f"Pack {pack!r} does not ship with the kit.")
        yield source


def is_ignored_entry(name: str, *, is_dir: bool) -> bool:
    if is_dir:
        return name in IGNORED_DIRS
    return name in IGNORED_FILES or name.endswith(".pyc")


def open_regular_nofollow(path: Path) -> BufferedReader:
    fd = open_fd(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    try:
        if not S_ISREG(fstat(fd).st_mode):
            raise ReelError(f"Expected a regular file: {path}.")
    except BaseException:
        close(fd)
        raise
    return fdopen(fd, "rb")


def read_regular_bytes_nofollow(path: Path) -> bytes:
    with open_regular_nofollow(path) as stream:
        return stream.read()


def scan_pack_tree(source: Path, *, allow_non_regular: bool) -> dict[str, PackEntry]:
    entries: dict[str, PackEntry] = {}

    def walk(directory: Path, prefix: Path) -> None:
        for child in sorted(directory.iterdir(), key=lambda item: item.name):
            info = child.lstat()
            rel = prefix / child.name
            rel_posix = rel.as_posix()
            if S_ISDIR(info.st_mode):
                if not is_ignored_entry(child.name, is_dir=True):
                    walk(child, rel)
                continue
            if S_ISREG(info.st_mode):
                if is_ignored_entry(child.name, is_dir=False):
                    continue
                with open_regular_nofollow(child) as stream:
                    digest = file_digest(stream, "sha256").hexdigest()
                kind: Literal["file", "executable"] = "executable" if info.st_mode & 0o100 else "file"
                entries[rel_posix] = PackEntry(kind=kind, value=digest)
                continue
            if not allow_non_regular:
                raise ReelError(f"Kit pack contains an unsupported non-regular file: {rel_posix}.")
            if S_ISLNK(info.st_mode):
                entries[rel_posix] = PackEntry(kind="symlink", value=readlink(child))
            else:
                entries[rel_posix] = PackEntry(kind="special", value=str(S_IFMT(info.st_mode)))

    walk(source, Path())
    return entries


def compute_pack_digest(entries: dict[str, PackEntry]) -> str:
    records = [
        [ENTRY_TAG[entry.kind], rel_posix, entry.value] for rel_posix, entry in sorted(entries.items())
    ]
    return sha256(dumps(records).encode("utf-8")).hexdigest()


def stage_kit_pack(source: Path, destination: Path) -> tuple[dict[str, PackEntry], str]:
    entries = scan_pack_tree(source, allow_non_regular=False)
    destination.mkdir()
    for rel_posix, entry in entries.items():
        target = destination / rel_posix
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(source / rel_posix, target)
        chmod(target, 0o755 if entry.kind == "executable" else 0o644)
    pack_config = load_pack(destination)
    dependencies = resolve_pack_dependencies(destination, pack_config.dependencies)
    for pipeline_name, pipeline in pack_config.pipelines.items():
        resolve_pipeline(destination, pipeline_name, pipeline, dependencies)
    validate_pack_checks(pack_config, pack_checks(destination, pack_config, dependencies))
    return entries, compute_pack_digest(entries)


def verify_kit_pack(pack: str) -> None:
    ensure_outside_stage()
    with open_kit_pack(pack) as source, TemporaryDirectory() as scratch:
        stage_kit_pack(source, Path(scratch) / pack)


def check_pack_name_collision(packs_dir: Path, pack: str) -> None:
    for entry in packs_dir.iterdir():
        if normalize("NFD", entry.name).casefold() == pack and entry.name != pack:
            raise ReelError(f"Pack directory {entry.name!r} conflicts with pack name {pack!r}.")


def validate_installed_dir(root: Path, packs_dir: Path) -> Path:
    installed_dir = packs_dir / ".installed"
    if installed_dir.is_symlink():
        raise ReelError(f"Installed pack metadata directory must not be a symbolic link: {installed_dir}.")
    if installed_dir.exists():
        if not installed_dir.is_dir():
            raise ReelError(f"Installed pack metadata path is not a directory: {installed_dir}.")
        return channel_path(root, installed_dir)
    return installed_dir


def installed_marker_path(root: Path, packs_dir: Path, pack: str) -> Path:
    installed_dir = validate_installed_dir(root, packs_dir)
    return independent_file(installed_dir / pack, "Installed pack digest")


def write_installed_digest(root: Path, packs_dir: Path, pack: str, digest: str) -> None:
    installed_dir = validate_installed_dir(root, packs_dir)
    installed_dir.mkdir(exist_ok=True)
    marker = independent_file(channel_path(root, installed_dir) / pack, "Installed pack digest")
    write_atomically(marker, (digest + "\n").encode("ascii"), staging=packs_dir)


def read_installed_digest(marker: Path) -> str | None:
    try:
        contents = read_regular_bytes_nofollow(marker)
    except FileNotFoundError:
        return None
    try:
        return PACK_DIGEST_ADAPTER.validate_python(contents.decode("ascii").removesuffix("\n"))
    except (UnicodeDecodeError, ValidationError) as error:
        raise ReelError(f"Invalid installed pack digest in {marker}. Expected a SHA-256 hash.") from error


@dataclass(frozen=True)
class PackSwap:
    root: Path
    packs_dir: Path
    pack: str

    @property
    def target(self) -> Path:
        return self.packs_dir / self.pack

    @property
    def journal(self) -> Path:
        return self.packs_dir / f"{SWAP_PREFIX}{self.pack}"

    def install(
        self, prepared: Path, digest: str, *, expected_digest: str | None = None
    ) -> dict[str, PackEntry] | None:
        self.recover()
        self.journal.mkdir()
        candidate = self.journal / "candidate"
        copytree(prepared, candidate)
        ready = self.journal / "ready"
        # Until this marker exists, neither the channel pack nor its digest marker has moved.
        write_atomically(ready, (digest + "\n").encode("ascii"))
        try:
            if self.target.exists():
                previous = self.journal / "previous"
                self.target.rename(previous)
                if expected_digest is not None:
                    entries = scan_pack_tree(previous, allow_non_regular=True)
                    if compute_pack_digest(entries) != expected_digest:
                        self.recover()
                        return entries
            candidate.rename(self.target)
            write_installed_digest(self.root, self.packs_dir, self.pack, digest)
            ready.unlink()
        except BaseException:
            self.recover()
            raise
        discard_artifacts(self.journal)
        return None

    def recover(self) -> None:
        if not self.journal.exists() and not self.journal.is_symlink():
            return
        if self.journal.is_symlink() or self.target.is_symlink():
            raise ReelError(f"Cannot recover pack {self.pack!r} through a symbolic link.")
        ready = self.journal / "ready"
        if ready.exists():
            candidate = self.journal / "candidate"
            previous = self.journal / "previous"
            # Publishing the digest commits the swap once the candidate is in place.
            candidate_installed = not candidate.exists() and self.target.exists()
            if not (candidate_installed and self.digest_was_published(ready)):
                if candidate_installed:
                    self.target.rename(candidate)
                if previous.exists():
                    previous.rename(self.target)
            ready.unlink()
        discard_artifacts(self.journal)

    def digest_was_published(self, ready: Path) -> bool:
        marker = installed_marker_path(self.root, self.packs_dir, self.pack)
        try:
            installed = read_regular_bytes_nofollow(marker)
        except FileNotFoundError:
            return False
        expected = read_regular_bytes_nofollow(ready)
        if not expected:
            # Older journals used an empty ready marker.
            entries = scan_pack_tree(self.target, allow_non_regular=True)
            expected = (compute_pack_digest(entries) + "\n").encode("ascii")
        return installed == expected


def check_installed_pack_digests(root: Path) -> None:
    root = root.resolve()
    packs_dir = root / "packs"
    if not packs_dir.exists() and not packs_dir.is_symlink():
        return
    if packs_dir.is_symlink():
        raise ReelError(f"Channel packs path must not be a symbolic link: {packs_dir}.")
    resolved_packs = channel_path(root, packs_dir)
    for item in sorted(resolved_packs.iterdir(), key=lambda entry: entry.name):
        if item.name.startswith(SWAP_PREFIX):
            pack_name = item.name.removeprefix(SWAP_PREFIX)
            raise ReelError(
                f"Pack {pack_name!r} has an interrupted install or update. "
                f"Run reel pack update {pack_name} or reel pack add {pack_name} to recover."
            )
    installed_dir = validate_installed_dir(root, resolved_packs)
    if not installed_dir.exists():
        return
    for entry in sorted(installed_dir.iterdir(), key=lambda item: item.name):
        if entry.name in IGNORED_FILES:
            continue
        validate_name(entry.name, "pack")
        marker = independent_file(installed_dir / entry.name, "Installed pack digest")
        if read_installed_digest(marker) is None:
            raise ReelError(f"Missing installed pack digest: {marker}.")


def decode_text_lines(contents: bytes) -> list[str] | None:
    if b"\x00" in contents:
        return None
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError:
        return None
    *lines, final_line = text.split("\n")
    return [line + "\n" for line in lines] + ([final_line] if final_line else [])


def append_pair_diff(
    chunks: list[str],
    left_label: str,
    left_lines: list[str] | None,
    right_label: str,
    right_lines: list[str] | None,
) -> None:
    if left_lines is None or right_lines is None:
        chunks.append(f"Binary files {left_label} and {right_label} differ\n")
        return
    if not left_lines and not right_lines:
        chunks.append(f"--- {left_label}\n+++ {right_label}\n")
        return
    for line in unified_diff(left_lines, right_lines, fromfile=left_label, tofile=right_label):
        chunks.append(line)
        if not line.endswith("\n"):
            chunks.append("\n\\ No newline at end of file\n")


def format_pack_diff(
    pack: str,
    channel_dir: Path,
    channel_entries: dict[str, PackEntry],
    kit_dir: Path,
    kit_entries: dict[str, PackEntry],
) -> str:
    chunks: list[str] = []
    for rel_posix in sorted(set(channel_entries) | set(kit_entries)):
        left = channel_entries.get(rel_posix)
        right = kit_entries.get(rel_posix)
        if left == right:
            continue
        left_label = f"packs/{pack}/{rel_posix}"
        right_label = f"kit/{pack}/{rel_posix}"

        if left is not None and left.kind in ("symlink", "special"):
            detail_line = f"symbolic link -> {left.value!r}\n" if left.kind == "symlink" else "special file\n"
            if right is None:
                append_pair_diff(chunks, left_label, [detail_line], "/dev/null", [])
                continue
            right_lines = decode_text_lines((kit_dir / rel_posix).read_bytes())
            if right_lines is None:
                append_pair_diff(chunks, left_label, [detail_line], "/dev/null", [])
                chunks.append(f"new file mode {FILE_MODE[right.kind]}\n")
                chunks.append(f"Binary files /dev/null and {right_label} differ\n")
            else:
                append_pair_diff(chunks, left_label, [detail_line], right_label, right_lines)
            continue

        if left is None:
            if right is None:
                continue
            chunks.append(f"new file mode {FILE_MODE[right.kind]}\n")
            right_lines = decode_text_lines((kit_dir / rel_posix).read_bytes())
            append_pair_diff(chunks, "/dev/null", [], right_label, right_lines)
            continue

        if right is None:
            chunks.append(f"deleted file mode {FILE_MODE[left.kind]}\n")
            left_lines = decode_text_lines(read_regular_bytes_nofollow(channel_dir / rel_posix))
            append_pair_diff(chunks, left_label, left_lines, "/dev/null", [])
            continue

        if left.kind != right.kind:
            chunks.append(f"old mode {FILE_MODE[left.kind]}\nnew mode {FILE_MODE[right.kind]}\n")
            if left.value == right.value:
                chunks.append(f"--- {left_label}\n+++ {right_label}\n")
                continue
        left_lines = decode_text_lines(read_regular_bytes_nofollow(channel_dir / rel_posix))
        right_lines = decode_text_lines((kit_dir / rel_posix).read_bytes())
        append_pair_diff(chunks, left_label, left_lines, right_label, right_lines)
    return "".join(chunks)


@contextmanager
def locked_packs_dir(root: Path, pack: str, *, create: bool) -> Iterator[Path]:
    packs_dir = root / "packs"
    if packs_dir.is_symlink():
        raise ReelError(f"Channel packs path must not be a symbolic link: {packs_dir}.")
    if not packs_dir.exists():
        if not create:
            raise ReelError(f"Pack {pack!r} is not installed in this channel. Run reel pack add {pack}.")
        packs_dir.mkdir()
    resolved_packs = channel_path(root, packs_dir)
    lock_fd = open_directory_nofollow(resolved_packs, "Channel packs directory")
    try:
        flock(lock_fd, LOCK_EX)
        swap = PackSwap(root, resolved_packs, pack)
        if swap.journal.exists() or swap.journal.is_symlink():
            with hold_pack_video_locks(root, pack):
                swap.recover()
        check_pack_name_collision(resolved_packs, pack)
        yield resolved_packs
    finally:
        close(lock_fd)


def add_pack(root: Path, pack: str) -> None:
    ensure_outside_stage()
    root = root.resolve()
    with (
        open_kit_pack(pack) as source,
        TemporaryDirectory() as kit_scratch,
        locked_packs_dir(root, pack, create=True) as packs_dir,
    ):
        swap = PackSwap(root, packs_dir, pack)
        if swap.target.exists() or swap.target.is_symlink():
            if not swap.target.is_symlink() and swap.target.is_dir():
                raise ReelError(f"Pack {pack!r} already exists in this channel. Run reel pack update {pack}.")
            raise ReelError(f"Pack path already exists and is not a directory: {swap.target}.")
        installed_marker_path(root, packs_dir, pack)
        prepared = Path(kit_scratch) / pack
        _, digest = stage_kit_pack(source, prepared)
        swap.install(prepared, digest)


def update_pack(root: Path, pack: str, *, force: bool = False) -> PackUpdateResult:
    ensure_outside_stage()
    root = root.resolve()
    with (
        open_kit_pack(pack) as source,
        TemporaryDirectory() as kit_scratch,
        locked_packs_dir(root, pack, create=False) as packs_dir,
    ):
        swap = PackSwap(root, packs_dir, pack)
        target = swap.target
        if not target.exists() and not target.is_symlink():
            raise ReelError(f"Pack {pack!r} is not installed in this channel. Run reel pack add {pack}.")
        if target.is_symlink() or not target.is_dir():
            raise ReelError(f"Pack path must be an actual directory, not a file or symbolic link: {target}.")
        channel_path(root, target)
        marker = installed_marker_path(root, packs_dir, pack)
        installed_digest = read_installed_digest(marker)

        prepared = Path(kit_scratch) / pack
        kit_entries, kit_digest = stage_kit_pack(source, prepared)
        channel_entries = scan_pack_tree(target, allow_non_regular=True)
        channel_digest = compute_pack_digest(channel_entries)

        if channel_digest == kit_digest:
            if installed_digest == kit_digest:
                return PackUpdateResult(outcome="up_to_date")
            write_installed_digest(root, packs_dir, pack, kit_digest)
            return PackUpdateResult(outcome="baseline_recorded")

        if installed_digest == kit_digest and not force:
            return PackUpdateResult(outcome="kit_unchanged_local_edits")

        diff = format_pack_diff(pack, target, channel_entries, prepared, kit_entries)
        if installed_digest != channel_digest and not force:
            return PackUpdateResult(outcome="conflict", diff=diff)

        with hold_pack_video_locks(root, pack):
            conflicting_entries = swap.install(
                prepared, kit_digest, expected_digest=None if force else channel_digest
            )
        if conflicting_entries is not None:
            diff = format_pack_diff(pack, target, conflicting_entries, prepared, kit_entries)
            return PackUpdateResult(outcome="conflict", diff=diff)
        return PackUpdateResult(outcome="updated", diff=diff)
