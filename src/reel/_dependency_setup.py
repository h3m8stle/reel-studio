"""Hold the inherited cache lock and supervise one setup independently of the CLI."""

import os
import signal
import sys
from collections.abc import Sequence
from errno import EACCES, EAGAIN, ELOOP
from pathlib import Path
from select import select
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from time import monotonic, sleep

from reel.storage import write_atomically

DRAIN_SECONDS = 1.0


def executable_error(program: Path, pack: Path, uses: Sequence[str]) -> str:
    # Check both spellings: a link in the live pack can point out, and an
    # external alias can point in. Never replace a venv interpreter with its target.
    try:
        resolved = program.resolve(strict=True)
    except RuntimeError:  # Python 3.12 raises RuntimeError for a symlink loop.
        return f"Cannot resolve executable {program}."
    except OSError as error:
        if error.errno == ELOOP:
            return f"Cannot resolve executable {program}."
        if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            raise
        # Missing tools are diagnosed at launch, not while loading a cached entry.
        resolved = program.resolve()
    for path in (program, resolved):
        if any(parent.exists() and parent.samefile(pack) for parent in path.parents):
            return "Pack executable must be snapshot-relative."
        if program == resolved:
            break
    if resolved.is_file() and resolved.stat().st_nlink > 1:
        if any(resolved.samefile(pack / name) for name in uses):
            return "Pack executable must be snapshot-relative."
    return ""


class _SetupUnavailableError(Exception):
    """Retryable prerequisite failure before launch or after a confirmed drain."""


def _anchor() -> None:
    # Reserve the work PGID, but leave it once setup joins so that an empty
    # group is observable. This child is not the session leader.
    if os.read(0, 1):
        os.setpgid(0, os.getsid(0))
        os.write(1, b"M")
        os.read(0, 1)


def _empty(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Darwin may still have a group but no signalable members.
        return False
    return False


def _stop_writers(process: Popen[bytes], pgid: int) -> None:
    deadline = monotonic() + DRAIN_SECONDS
    while monotonic() < deadline:
        process.poll()
        if _empty(pgid) and process.returncode is not None:
            return
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        sleep(0.02)
    process.poll()


def _wait_for_setup(process: Popen[bytes], pgid: int, timeout: float) -> str:
    deadline = monotonic() + timeout
    while process.poll() is None:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return f"Setup timed out after {timeout:g} seconds."
        if select([sys.stdin], [], [], min(remaining, 0.05))[0]:
            return "Setup cancelled."
    if process.returncode:
        return f"Setup exited with status {process.returncode}."
    # Allow helpers to finish naturally. Killing any remaining worker makes
    # the result incomplete, even when the command itself returned zero.
    grace = min(deadline, monotonic() + 0.5)
    while not _empty(pgid):
        if monotonic() >= grace:
            return "Setup left workers running."
        if select([sys.stdin], [], [], 0.02)[0]:
            return "Setup cancelled."
    return ""


def _supervise(timeout: float, pack: Path, uses: list[str], command: list[str]) -> str | None:
    if select([sys.stdin], [], [], 0)[0]:
        return "Setup cancelled before launch."
    if sys.platform == "darwin":
        # UNIX03 killpg(1, 0) returns EPERM; legacy Darwin returns ESRCH
        # even for a nonempty group whose members fork/exit during iteration.
        try:
            os.killpg(1, 0)
        except PermissionError:
            pass
        except ProcessLookupError:
            return "Setup requires POSIX process group signalling."
    try:
        anchor = Popen(
            [sys.executable, "-I", "-m", "reel._dependency_setup", "--anchor"],
            cwd=Path.cwd(),
            stdin=PIPE,
            stdout=PIPE,
            process_group=0,
            shell=False,
        )
    except OSError as error:
        raise _SetupUnavailableError(f"Cannot start setup anchor: {error}") from error
    # No poll/wait/send_signal on the anchor until the last real group signal:
    # even if it dies, its unreaped PID prevents signalling a recycled PGID.
    try:
        if anchor.stdin is None or anchor.stdout is None:
            raise RuntimeError("Anchor pipes unavailable.")
        try:
            cwd = Path.cwd()
            program = cwd / command[0]
            if error_message := executable_error(program, pack, uses):
                return error_message
            # exec also reports EACCES for invalid command types such as directories and FIFOs.
            if not program.is_file() and program.exists():
                return f"Setup could not start: {command[0]}: Not a regular file"
        except OSError as error:
            raise _SetupUnavailableError(f"Cannot inspect executable {command[0]}: {error}") from error
        try:
            process = Popen(command, cwd=cwd, stdin=DEVNULL, process_group=anchor.pid, shell=False)
        except OSError as error:
            message = f"Setup could not start: {command[0]}: {error.strerror or error}"
            if error.errno in (EACCES, EAGAIN):
                raise _SetupUnavailableError(message) from error
            return message
        try:
            try:
                os.write(anchor.stdin.fileno(), b"M")
                readable, _, _ = select([anchor.stdout], [], [], DRAIN_SECONDS)
                acknowledged = bool(readable) and anchor.stdout.read(1) == b"M"
            except OSError:
                acknowledged = False
            if acknowledged:
                failure = _wait_for_setup(process, anchor.pid, timeout)
        finally:
            _stop_writers(process, anchor.pid)
    finally:
        if anchor.stdin is not None:
            anchor.stdin.close()
        if anchor.stdout is not None:
            anchor.stdout.close()
        try:
            anchor.wait(timeout=DRAIN_SECONDS)
        except TimeoutExpired:
            anchor.kill()
            anchor.wait(timeout=DRAIN_SECONDS)
    # A killed anchor may itself keep the group visible until wait(). After
    # reaping it the PGID can be reused: only a zero-signal probe is safe.
    if process.returncode is None or not _empty(anchor.pid):
        return None
    if not acknowledged:
        raise _SetupUnavailableError("Setup anchor handshake failed.")
    return failure


def _main() -> None:
    if sys.argv[1] == "--anchor":
        _anchor()
        return
    # Inherited SIG_IGN can auto-reap children, losing both status and PGID ownership.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    timeout, token, pack, count = sys.argv[2:6]
    start = 6 + int(count)
    record = Path(os.environ["REEL_DEPENDENCY_DIR"]).with_suffix(".attempt")
    pending = f"{token} pending\n".encode("ascii")
    with record.open("xb") as stream:
        stream.write(pending)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        failure = _supervise(float(timeout), Path(pack), sys.argv[6:start], sys.argv[start:])
    except _SetupUnavailableError as error:
        failure = str(error)
        outcome = "unavailable"
    else:
        if failure is None:
            raise SystemExit("Cannot confirm setup workers stopped.")
        outcome = "failure" if failure else "success"
    try:
        write_atomically(record, f"{token} {outcome}\n".encode("ascii"))
    except OSError as error:
        if not failure:
            raise
        # Reserve room for both causes in the parent's 2,000-byte diagnostic tail.
        setup = failure.encode(errors="replace")
        if len(setup) > 900:
            # Launch errors put the OS reason after the executable path.
            setup = setup[:450] + b"..." + setup[-450:]
        publication = str(error).encode(errors="replace")[:900]
        sys.stderr.buffer.write(setup + b"\nCannot publish setup completion record: " + publication + b"\n")
        raise SystemExit(1) from error
    if failure:
        raise SystemExit(failure)


if __name__ == "__main__":
    _main()
