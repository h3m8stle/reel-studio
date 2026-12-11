from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from ctypes import CDLL, get_errno
from errno import ELOOP
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import file_digest, sha256
from os import (
    O_CREAT,
    O_NOFOLLOW,
    O_NONBLOCK,
    O_RDONLY,
    O_RDWR,
    X_OK,
    access,
    close,
    environ,
    fdopen,
    fsencode,
    fstat,
    get_exec_path,
    pread,
    strerror,
)
from os import open as open_fd
from os.path import normpath
from pathlib import Path
from re import fullmatch
from secrets import token_hex
from shutil import copyfile, copyfileobj
from stat import S_ISDIR, S_ISREG
from subprocess import PIPE, STDOUT, Popen, TimeoutExpired
from sys import executable, platform
from tempfile import TemporaryFile
from time import monotonic, sleep
from types import FrameType
from typing import TextIO
from unicodedata import category

from reel.artifacts import discard_artifacts
from reel.channel import ReelError, StagePrerequisiteError, containing_channel, independent_file
from reel.pipeline import ResolvedDependency, dependency_digest, resolve_used_file
from reel.stage_environment import IN_STAGE_ENV, interrupt_on_termination
from reel.storage import write_atomically

CACHE_DIR_ENV = "REEL_CACHE_DIR"
DEPENDENCY_TIMEOUT_SECONDS = 30 * 60
_LOG_TAIL_BYTES = 2000


def _cache_path(variable: str, raw: str) -> Path:
    if not raw.strip() or any(category(char) == "Cc" for char in raw):
        raise StagePrerequisiteError(f"{variable} must be a valid directory path.")
    try:
        return Path(raw).expanduser()
    except RuntimeError as error:
        raise StagePrerequisiteError(f"{variable} must be a valid directory path.") from error


def _reject_cache_links(path: Path) -> None:
    for component in (path, *path.parents):
        if component.is_symlink():
            raise StagePrerequisiteError(f"Dependency cache path must not be a symbolic link: {component}.")


def resolve_cache_root(channel_root: Path) -> Path:
    if CACHE_DIR_ENV in environ:
        candidate = _cache_path(CACHE_DIR_ENV, environ[CACHE_DIR_ENV])
    elif xdg := environ.get("XDG_CACHE_HOME"):
        candidate = _cache_path("XDG_CACHE_HOME", xdg) / "reel"
    else:
        candidate = Path.home() / ".cache" / "reel"

    try:
        return _validated_cache_root(channel_root, candidate.absolute())
    except OSError as error:
        raise StagePrerequisiteError(f"Cannot inspect dependency cache {candidate}: {error}") from error


def _validated_cache_root(channel_root: Path, candidate: Path) -> Path:
    _reject_cache_links(candidate)
    cache = Path(normpath(candidate))
    if cache != candidate:
        # A missing component followed by ".." may lead back to a link.
        _reject_cache_links(cache)

    # Compare directory identities, not spelling: case aliases can name the same channel.
    channel = channel_root.resolve()
    if len(cache.parts) >= len(channel.parts):
        ancestor = Path(*cache.parts[: len(channel.parts)])
        overlaps = ancestor.exists() and ancestor.samefile(channel)
    else:
        ancestor = Path(*channel.parts[: len(cache.parts)])
        overlaps = cache.exists() and cache.samefile(ancestor)
    if overlaps or containing_channel(cache) is not None:
        raise StagePrerequisiteError(
            f"Shared dependency cache must live outside the channel and all other channels: {candidate}."
        )
    return cache


def _reject_channel(directory: Path) -> None:
    if (directory / "channel.yaml").is_file():
        raise StagePrerequisiteError(
            f"Shared dependency cache must live outside the channel and all other channels: {directory}."
        )


def ensure_cache_directory(path: Path, *, parents: bool = False) -> Path:
    try:
        if path.is_symlink():
            raise StagePrerequisiteError(f"Dependency cache path must not be a symbolic link: {path}.")
        _reject_channel(path)
        path.mkdir(parents=parents, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise StagePrerequisiteError(f"Dependency cache path must be a directory: {path}.")
    except OSError as error:
        raise StagePrerequisiteError(f"Cannot access dependency cache directory {path}: {error}") from error
    return path


def is_dependency_ready(target: Path, ready_path: Path, setup_digest: str) -> bool:
    expected = f"{setup_digest}\n".encode("ascii")
    try:
        if not S_ISREG(ready_path.lstat().st_mode):
            return False
        fd = open_fd(ready_path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except FileNotFoundError:
        return False
    with fdopen(fd, "rb") as stream:
        info = fstat(stream.fileno())
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        return stream.read(len(expected) + 1) == expected and not target.is_symlink() and target.is_dir()


def _raise_walk_error(error: OSError) -> None:
    raise error


def _witness(target: Path, relative: Path) -> Path:
    key = sha256(bytes(relative)).hexdigest()
    return target.with_suffix(f".{key}.witness")


def _proof(root: Path, relative: Path, copy: Path) -> bytes:
    # Bind the copied file to the exact tree, not just its name or bytes.
    digest = sha256(bytes(relative))
    for parent in relative.parents:
        info = (root / parent).lstat()
        digest.update(f":{info.st_dev}:{info.st_ino}".encode())
    with copy.open("rb") as stream:
        info = fstat(stream.fileno())
        digest.update(f":{info.st_dev}:{info.st_ino}:{info.st_mode}:".encode())
        digest.update(file_digest(stream, "sha256").digest())
    return digest.digest()


def _owns_marker(root: Path, marker: Path, target: Path, dep: ResolvedDependency) -> bool:
    # A case-insensitive filesystem may find Channel.yaml via channel.yaml.
    # Use the declared spelling for the proof, but require the same entry.
    for name in dep.uses:
        relative = Path(name)
        if relative.name.casefold() != "channel.yaml":
            continue
        declared = root / relative
        if declared.is_file() and not declared.is_symlink() and declared.samefile(marker):
            break
    else:
        return False
    witness = _witness(target, relative)
    copy = witness.with_suffix(".copy")
    if marker.is_symlink() or copy.is_symlink() or witness.is_symlink():
        return False
    if not copy.is_file() or not witness.is_file() or not copy.samefile(marker):
        return False
    if marker.stat().st_nlink != 2 or witness.stat().st_size != 32:
        return False
    return witness.read_bytes() == _proof(root, relative, marker)


def _inspect_tree(path: Path, target: Path, dep: ResolvedDependency, *, inputs: bool) -> None:
    if path.is_symlink() or not path.is_dir():
        return
    for directory, _, _ in path.walk(on_error=_raise_walk_error):
        marker = directory / "channel.yaml"
        if inputs and marker.is_file() and _owns_marker(path, marker, target, dep):
            if not (directory / ".git").exists():
                continue
        _reject_channel(directory)


def _restore_claim(claimed: Path, original: Path) -> None:
    # POSIX rename can replace even an occupied (empty) directory. Never
    # emulate exclusive rename with a separate existence check.
    libc = CDLL(None, use_errno=True)
    source, destination = fsencode(claimed), fsencode(original)
    if platform == "darwin":
        result = libc.renamex_np(source, destination, 0x4)  # RENAME_EXCL
    elif platform == "linux" and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, source, -100, destination, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise StagePrerequisiteError(f"Cannot exclusively restore {claimed} to {original}.")
    if result != 0:
        raise StagePrerequisiteError(f"Cannot restore {claimed} to {original}: {strerror(get_errno())}.")


def _claim_identity(journal: Path) -> tuple[int, int] | None:
    try:
        fd = open_fd(journal, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except FileNotFoundError:
        return None
    with fdopen(fd, "rb") as stream:
        info = fstat(fd)
        if S_ISREG(info.st_mode) and info.st_nlink == 1:
            match = fullmatch(rb"([0-9]{1,20}):([0-9]{1,20})\n", stream.read(43))
            if match:
                return int(match[1]), int(match[2])
    raise StagePrerequisiteError(f"Invalid dependency cleanup record: {journal}.")


def _verify_claim(claimed: Path, original: Path, expected: tuple[int, int]) -> None:
    info = claimed.lstat()
    if (info.st_dev, info.st_ino) != expected:
        _restore_claim(claimed, original)
        raise StagePrerequisiteError(f"Dependency tree changed during cleanup; restored {original}.")


def _clear_cache_directories(target: Path, dep: ResolvedDependency, *, keep_target: bool = False) -> None:
    # Claim trees under a private name, then check them together again before
    # deleting either. An interrupted claim is resumed under the same lock.
    snapshot = target.with_suffix(".inputs")
    claim = target.with_suffix(".removing")
    paths = (snapshot,) if keep_target else (snapshot, target)
    if claim.is_symlink():
        raise StagePrerequisiteError(f"Unsafe dependency cleanup directory: {claim}.")
    _reject_channel(claim)
    pending: list[tuple[Path, Path, Path, tuple[int, int], bool]] = []
    for path in paths:
        claimed = claim / path.name
        journal = claim / f"{path.name}.identity"
        expected = _claim_identity(journal)
        resumed = claimed.is_symlink() or claimed.exists()
        if resumed:
            if path.is_symlink() or path.exists():
                raise StagePrerequisiteError(f"Conflicting dependency cleanup trees: {path} and {claimed}.")
            if expected is None:
                raise StagePrerequisiteError(f"Missing cleanup record for {claimed}; cannot restore {path}.")
            _verify_claim(claimed, path, expected)
        elif path.is_symlink() or path.exists():
            info = path.lstat()
            expected = info.st_dev, info.st_ino
            _inspect_tree(path, target, dep, inputs=path == snapshot)
        else:
            # Interrupted after deleting the tree but before removing its record.
            if expected is not None:
                journal.unlink()
            continue
        pending.append((path, claimed, journal, expected, resumed))
    if pending:
        claim.mkdir(mode=0o700, exist_ok=True)
    for path, claimed, journal, expected, resumed in pending:
        if not resumed:
            # Stage outside the claim directory so an interrupted temporary
            # file cannot prevent removal of an otherwise empty directory.
            write_atomically(journal, f"{expected[0]}:{expected[1]}\n".encode(), staging=target.parent)
            path.rename(claimed)
            _verify_claim(claimed, path, expected)
    for path, claimed, _, expected, _ in pending:
        _verify_claim(claimed, path, expected)
        _inspect_tree(claimed, target, dep, inputs=path == snapshot)
    for _, claimed, journal, _, _ in pending:
        if claimed.is_symlink() or not claimed.is_dir():
            claimed.unlink()
        else:
            discard_artifacts(claimed)
        journal.unlink()
    if claim.exists():
        claim.rmdir()
    for name in dep.uses:
        if Path(name).name.casefold() == "channel.yaml":
            witness = _witness(target, Path(name))
            witness.unlink(missing_ok=True)
            witness.with_suffix(".copy").unlink(missing_ok=True)


def format_log_tail(log: TextIO) -> str:
    end = log.seek(0, 2)
    log.seek(max(0, end - _LOG_TAIL_BYTES))
    tail = log.read().strip()
    return f":\n{tail}" if tail else "."


def _read_setup_tail(log: TextIO) -> str:
    # An unconfirmed worker may still share the log offset after supervisor exit.
    try:
        fd = log.fileno()
        offset = max(0, fstat(fd).st_size - _LOG_TAIL_BYTES)
        return pread(fd, _LOG_TAIL_BYTES, offset).decode(errors="replace").strip()
    except OSError:
        return ""


def _verify_setup_inputs(pack_dir: Path, dep: ResolvedDependency) -> None:
    if not dep.uses:
        return
    if dependency_digest(pack_dir, dep.name, dep.version, dep.command, dep.uses) != dep.read_setup_digest():
        raise ReelError(f"Dependency {dep.name!r} inputs changed during preparation. Run reel tick again.")


def _snapshot_setup_inputs(pack_dir: Path, snapshot: Path, dep: ResolvedDependency) -> None:
    snapshot.mkdir(mode=0o700)
    for name in dep.uses:
        source = resolve_used_file(pack_dir, f"Dependency {dep.name!r}", name, prerequisite=True)
        destination = snapshot / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o600 | (source.stat().st_mode & 0o111)
        if destination.name.casefold() == "channel.yaml":
            target = snapshot.with_suffix("")
            if destination.is_file() and _owns_marker(snapshot, destination, target, dep):
                continue
            witness = _witness(target, Path(name))
            copy = witness.with_suffix(".copy")
            with source.open("rb") as stream, copy.open("xb") as staged:
                copyfileobj(stream, staged)
            copy.chmod(mode)
            with witness.open("xb") as record:
                record.write(_proof(snapshot, Path(name), copy))
            destination.hardlink_to(copy)
        else:
            copyfile(source, destination)
            destination.chmod(mode)
    _verify_setup_inputs(snapshot, dep)


class _UnconfirmedSetupError(StagePrerequisiteError):
    """Neither cache tree is safe to touch."""


def _consume_attempt(target: Path, token: str | None = None) -> bytes | None:
    path = target.with_suffix(".attempt")
    try:
        fd = open_fd(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except FileNotFoundError:
        if token is None:
            return None
        raise _UnconfirmedSetupError(f"No setup completion record for {target}.") from None
    with fdopen(fd, "rb") as stream:
        info = fstat(fd)
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _UnconfirmedSetupError(f"Invalid setup record: {path}.")
        data = stream.read(64)
    attempt = data[:32]
    if (
        len(attempt) != 32
        or not all(byte in b"0123456789abcdef" for byte in attempt)
        or (token is not None and attempt != token.encode("ascii"))
        or data[32:] not in (b" success\n", b" failure\n", b" unavailable\n")
    ):
        raise _UnconfirmedSetupError(f"Cannot confirm setup workers stopped; cache quarantined: {path}.")
    path.unlink()
    return data[33:-1]


def _lock_cache(fd: int, path: Path) -> None:
    deadline = monotonic() + 2
    while True:
        try:
            flock(fd, LOCK_EX | LOCK_NB)
            return
        except BlockingIOError:
            if monotonic() >= deadline:
                raise StagePrerequisiteError(f"Dependency cache is busy: {path}. Try again later.") from None
            sleep(0.05)


def _run_setup(dep: ResolvedDependency, snapshot: Path, target: Path, lock_fd: int) -> None:
    terminated = False
    token = token_hex(16)

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        # Never raise between fork and receiving the process handle, or during cleanup.
        nonlocal terminated
        terminated = True

    @contextmanager
    def defer_interruption() -> Iterator[None]:
        try:
            with interrupt_on_termination(request_stop):
                yield
        finally:
            # An advisory check may downgrade a teardown error, never an owner interrupt.
            if terminated:
                raise KeyboardInterrupt

    label = f"Dependency {dep.name!r} ({dep.version})"
    env = {
        **environ,
        IN_STAGE_ENV: "1",
        "REEL_DEPENDENCY_NAME": dep.name,
        "REEL_DEPENDENCY_VERSION": dep.version,
        "REEL_DEPENDENCY_DIR": str(target),
    }
    # Resolve PATH as seen from the snapshot. Pin the selected executable;
    # a second search by Popen could otherwise fall through to the live pack.
    program = dep.command[0]
    if "/" not in program:
        # The snapshot itself can contain ':'. Never serialize it back into PATH.
        inspection_error: OSError | None = None
        denied: Path | None = None
        for directory in get_exec_path(env):
            candidate = snapshot / directory / program
            try:
                info = candidate.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as error:
                # Keep searching: a later usable entry still wins.
                if error.errno != ELOOP and inspection_error is None:
                    inspection_error = error
                continue
            if not S_ISDIR(info.st_mode) and access(candidate, X_OK):
                program = str(candidate)
                break
            if denied is None and S_ISREG(info.st_mode):
                denied = candidate
        else:
            if inspection_error is not None:
                raise StagePrerequisiteError(
                    f"{label}: Cannot inspect executable {inspection_error.filename or program}: "
                    f"{inspection_error}"
                ) from inspection_error
            if denied is not None:
                raise StagePrerequisiteError(f"{label}: {denied} is not executable.")
            raise ReelError(f"{label} could not start: {program!r} not found.")
    dep.validate_executable(snapshot / program)
    with TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
        with defer_interruption():
            try:
                # Only the CLI owns the write end. Even SIGKILL signals EOF to
                # the supervisor, which keeps the cache locked during teardown.
                process = Popen(
                    [
                        executable,
                        "-I",
                        "-m",
                        "reel._dependency_setup",
                        "--",
                        str(DEPENDENCY_TIMEOUT_SECONDS),
                        token,
                        str(dep.pack_dir.absolute()),
                        str(len(dep.uses)),
                        *dep.uses,
                        program,
                        *dep.command[1:],
                    ],
                    cwd=snapshot,
                    env=env,
                    stdin=PIPE,
                    stdout=log,
                    stderr=STDOUT,
                    start_new_session=True,
                    pass_fds=(lock_fd,),
                    shell=False,
                    text=True,
                )
            except OSError as error:
                # A caller's signal handler may also raise during Popen. Leave
                # both trees for recovery under the inherited lock on retry.
                raise StagePrerequisiteError(f"{label} could not start: {error.strerror or error}") from error

            try:
                deadline = monotonic() + DEPENDENCY_TIMEOUT_SECONDS + 4
                while not terminated and monotonic() < deadline:
                    try:
                        process.wait(timeout=0.1)
                        break
                    except TimeoutExpired:
                        continue
            finally:
                if process.stdin is not None:
                    process.stdin.close()
            try:
                process.wait(timeout=2 if terminated else 0)
            except (TimeoutExpired, OSError) as error:
                raise _UnconfirmedSetupError(f"Cannot confirm setup stopped for {target}: {error}") from error
            try:
                outcome = _consume_attempt(target, token)
            except (_UnconfirmedSetupError, OSError) as error:
                tail = _read_setup_tail(log)
                reason = f"{error}\n{tail}" if tail else str(error)
                raise _UnconfirmedSetupError(f"{label}: {reason}") from error
            # Only a matching terminal record authorizes cleanup after launch.
            if terminated:
                _clear_cache_directories(target, dep)
                return
            if outcome == b"success":
                if process.returncode != 0:
                    _clear_cache_directories(target, dep)
                    raise ReelError(f"{label} setup failed{format_log_tail(log)}")
                return

            # Cleanup and log I/O cannot change the confirmed result's retry class.
            unavailable = outcome == b"unavailable"
            error_type = StagePrerequisiteError if unavailable else ReelError
            try:
                detail = format_log_tail(log)
            except OSError as error:
                detail = f": Cannot read setup log: {error}"
                if tail := _read_setup_tail(log):
                    detail += f"\n{tail}"
            message = f"{label} setup {'unavailable' if unavailable else 'failed'}{detail}"
            try:
                _clear_cache_directories(target, dep)
            except (StagePrerequisiteError, OSError) as error:
                raise error_type(f"{message}\nCache cleanup failed: {error}") from error
            raise error_type(message)


def prepare_dependency(cache_root: Path, pack_dir: Path, dep: ResolvedDependency) -> Path:
    root_dir = ensure_cache_directory(cache_root, parents=True)
    deps_dir = ensure_cache_directory(root_dir / "dependencies")
    name_dir = ensure_cache_directory(deps_dir / dep.name)
    version_dir = ensure_cache_directory(name_dir / dep.version)

    digest = dep.read_setup_digest()
    target = version_dir / digest
    snapshot = target.with_suffix(".inputs")
    ready_path = target.with_suffix(".ready")
    lock_path = target.with_suffix(".lock")

    try:
        _reject_channel(target)
        if not lock_path.exists():
            _reject_channel(snapshot)
        lock_fd = open_fd(lock_path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
    except OSError as error:
        raise StagePrerequisiteError(f"Cannot lock dependency cache {lock_path}: {error}") from error
    try:
        if not S_ISREG(fstat(lock_fd).st_mode):
            raise StagePrerequisiteError(f"Dependency cache lock must be a regular file: {lock_path}.")
        _lock_cache(lock_fd, lock_path)
        if containing_channel(version_dir) is not None:
            raise StagePrerequisiteError(f"Dependency cache must live outside the channel: {version_dir}.")
        _consume_attempt(target)
        _reject_channel(target)
        _inspect_tree(snapshot, target, dep, inputs=True)
        if is_dependency_ready(target, ready_path, digest):
            return target

        if ready_path.is_symlink() or ready_path.exists():
            if ready_path.is_dir() and not ready_path.is_symlink():
                raise StagePrerequisiteError(f"Dependency ready marker must be a regular file: {ready_path}.")
            ready_path.unlink()

        _clear_cache_directories(target, dep)
        try:
            target.mkdir(mode=0o755)
            _snapshot_setup_inputs(pack_dir, snapshot, dep)
        except Exception:
            _clear_cache_directories(target, dep)
            raise
        _run_setup(dep, snapshot, target, lock_fd)
        try:
            if target.is_symlink() or not target.is_dir():
                raise ReelError(f"Dependency {dep.name!r} did not leave a valid directory at {target}.")
            _reject_channel(target)
            _verify_setup_inputs(pack_dir, dep)
        except Exception:
            _clear_cache_directories(target, dep)
            raise
        _clear_cache_directories(target, dep, keep_target=True)
        independent_file(ready_path, "Dependency ready marker")
        write_atomically(ready_path, f"{digest}\n".encode("ascii"), staging=version_dir)
        return target
    except OSError as error:
        raise StagePrerequisiteError(f"Cannot prepare dependency cache {target}: {error}") from error
    finally:
        # The supervisor shares this open file description until all writers stop.
        close(lock_fd)


def prepare_dependencies(
    channel_root: Path,
    pack_dir: Path,
    dependencies: Mapping[str, ResolvedDependency],
) -> dict[str, Path]:
    if not dependencies:
        return {}
    cache_root = resolve_cache_root(channel_root)
    # Dependency identity is an unordered mapping in both stage and check fingerprints.
    return {name: prepare_dependency(cache_root, pack_dir, dep) for name, dep in sorted(dependencies.items())}
