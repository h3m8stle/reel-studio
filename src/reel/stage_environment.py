from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import CDLL, c_int, c_uint, c_uint64, c_void_p, create_string_buffer, get_errno, set_errno, sizeof
from dataclasses import dataclass
from errno import ECONNRESET, EINTR, ENOTCONN, EPIPE
from functools import cache
from json import JSONDecodeError
from json import load as load_reply
from marshal import dumps
from os import environ, killpg, strerror
from pathlib import Path
from signal import SIG_DFL, SIG_IGN, SIGHUP, SIGINT, SIGKILL, SIGTERM, default_int_handler, getsignal, signal
from socket import MSG_NOSIGNAL, SHUT_WR, socket, socketpair
from struct import Struct
from subprocess import DEVNULL, STDOUT, Popen, TimeoutExpired, run
from tempfile import TemporaryFile
from threading import Event, Thread, current_thread, get_native_id, main_thread
from time import monotonic, sleep
from types import FrameType
from typing import TextIO, cast

from reel.storage import write_atomically

IN_STAGE_ENV = "REEL_IN_STAGE"
COMMAND_CLEANUP_SECONDS = 5.0
PENDING_COMMAND_FILE = "pending-command"
AGENT_SCRATCH_SUFFIX = ".agent"
_DARWIN_PROBE_LIVE = 3
_DARWIN_EXIT_READY = b"R"
_DARWIN_EXIT_ACCEPTED = b"A"

type _NativeCommand = tuple[bytes, list[bytes], dict[bytes, bytes]]
type _SupervisorRequest = tuple[_NativeCommand, str, str, str, float, float, float, bool]
type _SupervisorReply = tuple[str, int | str | tuple[int | None, str, str | None]]
_BOOTSTRAP_LIBRARY_PATHS = (
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
    "DYLD_FALLBACK_FRAMEWORK_PATH",
)

# A trusted interpreter establishes the session first. Popen then returns PID
# ownership without waiting for pack chdir, PATH lookup, or target exec.
_COMMAND_BOOTSTRAP = """\
import marshal
import os
import signal
import sys

fd, request_fd, reap_login = map(int, sys.argv[2:])
os.set_inheritable(fd, False)
# Only the supervisor writes to this private socket.
with os.fdopen(request_fd, "rb") as stream:
    cwd, command, env = marshal.load(stream)
if reap_login:
    # This isolated session leader, never the CLI, adopts orphaned login
    # helpers. ECHILD proves completion even without a readable procfs.
    from ctypes import CDLL, get_errno
    pr_set_child_subreaper = 36
    if CDLL(None, use_errno=True).prctl(pr_set_child_subreaper, 1, 0, 0, 0):
        raise OSError(get_errno(), "Cannot supervise login descendants")
    login_pid = os.fork()
    if login_pid:
        result = None
        while True:
            try:
                pid, status = os.waitpid(-1, 0)
            except ChildProcessError:
                break
            if pid == login_pid:
                result = os.waitstatus_to_exitcode(status)
        if result is None:
            os._exit(1)
        # Separate from the target's exec error at the start of this file.
        os.pwrite(fd, b"drained", 32)
        os._exit(result if result >= 0 else 128 - result)

# Python ignores signals that Popen would normally restore for the target.
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
    if (signum := getattr(signal, name, None)) is not None:
        signal.signal(signum, signal.SIG_DFL)

phase = "cwd"
try:
    os.chdir(cwd)
    phase = "exec"
    os.execvpe(command[0], command, env)
except OSError as error:
    os.write(fd, f"{phase} {error.errno}".encode("ascii"))
    os._exit(127)
"""

_SUPERVISOR_WORKER = """\
import json
import marshal
import os
import signal
import sys
from socket import socket

# The controller uses SIGINT for cancellation, even if its parent ignored it.
signal.signal(signal.SIGINT, signal.default_int_handler)

sys.path.insert(0, sys.argv[1])
from reel import stage_environment
mode, _, *args = sys.argv[2:]
if mode == "probe":
    pgid, unique_id, agent = map(int, args)
    if agent:
        drained = (
            unique_id and stage_environment._darwin_session_replaced(pgid, unique_id)
        ) or stage_environment._darwin_session_drained(pgid)
    else:
        drained = stage_environment._command_group_is_drained(pgid, signalled=False)
    sys.exit(0 if drained else stage_environment._DARWIN_PROBE_LIVE)

request_fd, outcome_fd, lock_fd = map(int, args)
os.set_inheritable(outcome_fd, False)
reap_descendants = False
reply = None
try:
    # Only the trusted parent has the other end of this socket.
    with socket(fileno=request_fd) as controller:
        with controller.makefile("rb") as stream:
            request = marshal.load(stream)
        if sys.platform == "linux":
            login = request[-1]
            # Stay outside the target session. When the original group dies,
            # helpers that changed groups are adopted here, even across forks.
            from ctypes import CDLL, get_errno
            if CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):
                # No bootstrap has been launched: report a prerequisite error,
                # not a missing reply (which would imply uncertain cleanup).
                phase = "login" if login else "agent"
                reply = "prerequisite", f"Cannot adopt {phase} descendants: {os.strerror(get_errno())}"
            else:
                try:
                    namespace = stage_environment.command_pid_namespace()
                except OSError as error:
                    reply = "prerequisite", f"Cannot identify PID namespace before launch: {error}"
                else:
                    reap_descendants = True
                    reply = stage_environment._supervise(request, lock_fd, controller, namespace)
                    # Do not change the normal agent-exit contract. Cancellation,
                    # timeout and loss of the controller require a full drain.
                    if not login and reply[0] in ("exit", "completed-interrupt"):
                        reap_descendants = False
        else:
            reply = stage_environment._supervise(request, lock_fd, controller)
except KeyboardInterrupt:
    reply = "interrupt", 0
finally:
    if reap_descendants:
        # Cancellation is already settled. A controller deadline racing the
        # final reap must not interrupt publication of the drain proof.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        # The controller can time out and leave, but this worker still owns
        # the video lock until all descendants have exited. Never signal an
        # adopted helper by PID or assume that it stayed in the target group.
        # Linux __WNOTHREAD excludes observer children of the daemon launcher.
        # The main thread owns the target bootstrap and its adopted descendants.
        # An observer stuck inside Popen before exec must not delay the reply.
        wait_own_children = 0x20000000
        while True:
            try:
                os.waitpid(-1, wait_own_children)
            except ChildProcessError:
                break
        # Only this subreaper can attest to all its descendants exiting.
        # Publish while still holding the inherited lock. An absent worker
        # leaves the original identity for conservative session recovery.
        if reply is not None and reply[0] in ("cleanup", "interrupt", "timeout"):
            stage_environment._record_agent_drain(request[3], namespace)
with os.fdopen(outcome_fd, "w", encoding="ascii") as stream:
    json.dump(reply, stream)
"""


class CompletedCommandInterrupt(KeyboardInterrupt):
    """An interrupt after the command was known complete, with no group cleanup needed."""


class CommandCleanupError(OSError):
    """A stopped command's process group could not be confirmed drained."""


@contextmanager
def _defer_interrupts(*, agent: bool = False) -> Iterator[Callable[[], bool]]:
    interrupted = False

    def record_interrupt(_signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = True

    # Don't mask SIGINT across Popen: an executed command would inherit the mask.
    with ExitStack() as handlers:
        if current_thread() is main_thread():
            for signum in (SIGINT, SIGTERM, SIGHUP) if agent else (SIGINT,):
                previous = getsignal(signum)
                default = default_int_handler if signum == SIGINT else SIG_DFL
                # A background shell can leave SIGINT ignored across exec.
                # Own these signals during agent dispatch, not custom callbacks.
                if previous == default or (agent and previous == SIG_IGN):
                    signal(signum, record_interrupt)
                    handlers.callback(signal, signum, previous)
        yield lambda: interrupted
    # Check the flag after restoration: the outgoing handler may have
    # recorded a SIGINT while it was still installed during the handoff.
    if interrupted:
        raise KeyboardInterrupt


def prepare_agent_scratch(scratch: Path) -> None:
    write_atomically(scratch.parent / PENDING_COMMAND_FILE, f"preparing {scratch.name}\n".encode("ascii"))


def _record_agent_drain(directory: str, namespace: str) -> None:
    scratch = Path(directory)
    record = f"drained {namespace} {scratch.name}\n".encode("ascii")
    write_atomically(scratch.parent / PENDING_COMMAND_FILE, record)


def run_command_process(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log: TextIO,
    lock_fd: int,
    timeout: float,
    scratch: Path,
    stdin: int = DEVNULL,
    stderr: int = STDOUT,
    login: bool = False,
) -> int:
    # Convert to native bytes before either isolated interpreter can apply its locale.
    native = (
        os.fsencode(cwd),
        [os.fsencode(arg) for arg in command],
        {os.fsencode(key): os.fsencode(value) for key, value in env.items()},
    )
    deadline = monotonic() + timeout
    if sys.platform == "darwin" or (sys.platform == "linux" and scratch.suffix == AGENT_SCRATCH_SUFFIX):
        return _run_isolated_command(
            native, command[0], str(cwd), scratch, log, lock_fd, timeout, deadline, stdin, stderr, login
        )
    try:
        if sys.platform == "linux":
            _require_visible_procfs()
        namespace = command_pid_namespace()
    except OSError as error:
        from reel.channel import StagePrerequisiteError

        raise StagePrerequisiteError(f"Cannot start command: {error}") from error
    return _run_command(
        native,
        command[0],
        str(cwd),
        scratch,
        log,
        lock_fd,
        timeout,
        deadline,
        namespace=namespace,
        stdin=stdin,
        stderr=stderr,
        login=login,
    )


@contextmanager
def _track_command(
    scratch: Path, deadline: float, *, login: bool
) -> Iterator[tuple[Callable[[int, str], None], Callable[[], None]]]:
    journal = scratch.parent / PENDING_COMMAND_FILE
    draft = scratch / journal.name
    identity = b""

    def publish(record: bytes) -> None:
        with draft.open("xb") as stream:
            stream.write(record)
        draft.replace(journal)

    def record_pid(pid: int, namespace: str) -> None:
        nonlocal identity
        record = f"{pid} {namespace} {scratch.name}".encode("ascii")
        if sys.platform == "darwin" and scratch.suffix == AGENT_SCRATCH_SUFFIX:
            if unique_id := _darwin_unique_id(pid):
                record += f" darwin:{unique_id}".encode("ascii")
        elif generation := _command_generation(pid, namespace, deadline):
            record += b" " + generation.encode()
        record += b"\n"
        if login and sys.platform == "linux":
            record += f"login {os.getpid()}\n".encode("ascii")
        # Do not send the target request until its complete identity is visible.
        publish(record)
        identity = record

    def record_signal() -> None:
        if identity:
            publish(identity + b"killed\n")

    retain = False
    try:
        yield record_pid, record_signal
    except CommandCleanupError:
        retain = True
        raise
    finally:
        # Agent scratch stays journalled until its owner finishes deleting it,
        # even if the CLI dies after the worker observes the agent's exit.
        if not retain and scratch.suffix != AGENT_SCRATCH_SUFFIX:
            journal.unlink(missing_ok=True)


def _bootstrap_environment() -> dict[str, str]:
    # Only the harness's library search paths are needed by trusted interpreters.
    # Target settings (including preload hooks) travel over the private socket.
    return {key: environ[key] for key in _BOOTSTRAP_LIBRARY_PATHS if key in environ}


def _run_command(
    native: _NativeCommand,
    executable: str,
    cwd: str,
    scratch: Path,
    log: TextIO,
    lock_fd: int,
    timeout: float,
    deadline: float,
    *,
    namespace: str = "-",
    stdin: int = DEVNULL,
    stderr: int = STDOUT,
    login: bool = False,
    confirm_exit: Callable[[Callable[[], bool]], None] | None = None,
) -> int:
    completed = False
    supervisor, bootstrap = socketpair()
    try:
        with (
            supervisor,
            bootstrap,
            TemporaryFile() as start_error,
            _track_command(scratch, deadline, login=login) as (record_pid, record_signal),
            ExitStack() as interrupts,
        ):
            agent = scratch.suffix == AGENT_SCRATCH_SUFFIX
            interrupted = interrupts.enter_context(_defer_interrupts(agent=agent))
            error_fd = start_error.fileno()
            request_fd = bootstrap.fileno()
            request = dumps(native)
            reap_login = login and sys.platform == "linux"
            supervisor.setblocking(False)
            if monotonic() >= deadline:
                raise TimeoutExpired(executable, timeout)
            # Do not use Popen as a context manager: its exit waits without
            # a deadline, even after we failed to stop a kernel-stalled child.
            process = Popen(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _COMMAND_BOOTSTRAP,
                    "--",
                    str(error_fd),
                    str(request_fd),
                    str(int(reap_login)),
                ],
                env=_bootstrap_environment(),
                stdin=stdin,
                stdout=log,
                stderr=stderr,
                # Preserve the inherited video lock across target exec and CLI termination.
                pass_fds=(lock_fd, error_fd, request_fd),
                start_new_session=True,
                shell=False,
            )
            try:
                bootstrap.close()
                record_pid(process.pid, namespace)
                _wait_for_process_exit(
                    process.pid,
                    executable,
                    timeout,
                    deadline,
                    interrupted,
                    supervisor,
                    request,
                    wait_for_helpers=login and not reap_login,
                )
                if reap_login and os.pread(error_fd, 7, 32) != b"drained":
                    # The supervisor itself died. Still own its unreaped PGID;
                    # cancel the group rather than trusting the exit status.
                    raise OSError("Login supervisor exited without confirming shutdown.")
                # Darwin's controller must settle its own interrupts before
                # this worker can release the unreaped group leader.
                if confirm_exit is not None:
                    confirm_exit(interrupted)
                interrupts.close()
                completed = True
            except CommandCleanupError:
                raise
            except (KeyboardInterrupt, TimeoutExpired, OSError) as error:
                try:
                    # Keep deferring interrupts until the failure is unwinding.
                    interrupts.enter_context(_defer_interrupts(agent=agent))
                    if isinstance(error, ChildProcessError):
                        # Without our child we no longer pin the PGID.
                        raise error
                    _stop_command_group(process, record_signal, namespace, agent=agent)
                except (OSError, TimeoutExpired) as cleanup_error:
                    if isinstance(error, TimeoutExpired):
                        reason = f"timed out after {timeout:g} seconds"
                    elif isinstance(error, KeyboardInterrupt):
                        reason = "was interrupted"
                    else:
                        reason = f"supervision failed ({error})"
                    if isinstance(cleanup_error, TimeoutExpired):
                        detail = f"cleanup deadline of {COMMAND_CLEANUP_SECONDS:g} seconds expired"
                    else:
                        detail = str(cleanup_error)
                    raise CommandCleanupError(
                        f"Command {reason}; could not confirm its process group stopped: {detail}."
                    ) from cleanup_error
                raise
            result = process.wait()
            if login:
                prepare_agent_scratch(scratch)
            start_error.seek(0)
            if message := start_error.read(32).rstrip(b"\0"):
                phase, number = message.split()
                errno = int(number)
                raise OSError(errno, strerror(errno), cwd if phase == b"cwd" else executable)
            return result
    except KeyboardInterrupt as error:
        if completed:
            raise CompletedCommandInterrupt from error
        raise


def _wait_for_process_exit(
    pid: int,
    executable: str,
    timeout: float,
    deadline: float,
    interrupted: Callable[[], bool],
    supervisor: socket,
    request: bytes,
    *,
    wait_for_helpers: bool,
) -> None:
    """Observe exit without reaping, so the leader still pins the group."""
    if sys.platform == "darwin":
        probe = _darwin_exit_probe(pid)
    else:

        def probe() -> bool:
            return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None

    pending: memoryview[int] | None = memoryview(request)
    delay = 0.0005
    while True:
        exited = probe()
        if interrupted():
            raise KeyboardInterrupt
        if exited:
            if not wait_for_helpers:
                return
            # A login helper may still own scratch. Keep the leader pinned and
            # cancellation armed until the session is quiescent, before
            # Darwin acknowledges completion or either platform calls wait().
            if sys.platform == "darwin":
                drained = _darwin_session_drained(pid)
            else:
                drained = _command_group_is_drained(pid, signalled=False)
            if interrupted():
                raise KeyboardInterrupt
            if drained and monotonic() < deadline:
                return
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutExpired(executable, timeout)
        if pending is not None:
            previous = pending
            pending = _send_command_request(supervisor, previous)
            if pending is not previous:
                continue
        delay = min(delay * 2, 0.05)
        sleep(min(delay, remaining))


def _send_command_request(
    supervisor: socket, pending: memoryview[int], *, finish: bool = True
) -> memoryview[int] | None:
    # A bootstrap that does not read must not hold up timeout or interrupt handling.
    try:
        sent = supervisor.send(pending, MSG_NOSIGNAL)
        if sent == len(pending):
            if finish:
                supervisor.shutdown(SHUT_WR)
            return None
    except BlockingIOError:
        return pending
    except OSError as error:
        if error.errno not in (EPIPE, ECONNRESET, ENOTCONN):
            raise
        # The bootstrap exited before it could receive the payload.
        return None
    return pending[sent:] if sent else pending


def _worker_args(mode: str, *args: str) -> list[str]:
    # The worker needs only the stdlib and this module, not the harness's
    # installed dependencies or site hooks.
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        _SUPERVISOR_WORKER,
        str(Path(__file__).resolve().parents[1]),
        mode,
        "--",
        *args,
    ]


def _supervise(
    request: _SupervisorRequest, lock_fd: int, controller: socket, namespace: str = "-"
) -> _SupervisorReply:
    global COMMAND_CLEANUP_SECONDS
    native, executable, cwd, scratch, timeout, deadline, COMMAND_CLEANUP_SECONDS, login = request
    try:
        return "exit", _run_command(
            native,
            executable,
            cwd,
            Path(scratch),
            sys.stdout,
            lock_fd,
            timeout,
            deadline,
            namespace=namespace,
            stdin=0,
            stderr=2,
            login=login,
            confirm_exit=lambda interrupted: _confirm_exit(controller, interrupted),
        )
    except CommandCleanupError as error:
        return "cleanup", str(error)
    except CompletedCommandInterrupt:
        return "completed-interrupt", 0
    except KeyboardInterrupt:
        return "interrupt", 0
    except TimeoutExpired:
        return "timeout", 0
    except OSError as error:
        return "oserror", (error.errno, error.strerror or str(error), error.filename)


def _confirm_exit(controller: socket, interrupted: Callable[[], bool]) -> None:
    try:
        controller.sendall(_DARWIN_EXIT_READY, MSG_NOSIGNAL)
        controller.settimeout(0.05)
        while not interrupted():
            try:
                response = controller.recv(1)
            except TimeoutError:
                continue
            if response == _DARWIN_EXIT_ACCEPTED:
                return
            break
    except (BrokenPipeError, ConnectionResetError):
        pass
    if interrupted():
        raise KeyboardInterrupt
    # Losing the controller without explicit cancellation must not kill
    # background work. Retain the journal so recovery can check it safely.
    raise CommandCleanupError("Command completion could not be confirmed by the CLI.")


def _target_published(scratch: Path) -> bool:
    journal = scratch.parent / PENDING_COMMAND_FILE
    try:
        fd = os.open(journal, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            return stream.read(513) != f"preparing {scratch.name}\n".encode("ascii")
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _run_isolated_command(
    native: _NativeCommand,
    executable: str,
    cwd: str,
    scratch: Path,
    log: TextIO,
    lock_fd: int,
    timeout: float,
    deadline: float,
    stdin: int,
    stderr: int,
    login: bool,
) -> int:
    # XNU can stall during group operations. On Linux, the worker also
    # adopts agent helpers outside the signalled group. The controller's
    # deadline bounds the CLI, not the inherited lock's lifetime.
    controller, worker = socketpair()
    completed = False
    try:
        with (
            controller,
            worker,
            TemporaryFile(mode="w+", encoding="ascii") as outcome,
            _defer_interrupts(agent=scratch.suffix == AGENT_SCRATCH_SUFFIX) as interrupted,
        ):
            request_fd, outcome_fd = worker.fileno(), outcome.fileno()
            request = dumps(
                (native, executable, cwd, str(scratch), timeout, deadline, COMMAND_CLEANUP_SECONDS, login)
            )
            controller.setblocking(False)
            process = subprocess.Popen(
                _worker_args("command", str(request_fd), str(outcome_fd), str(lock_fd)),
                env=_bootstrap_environment(),
                stdin=stdin,
                stdout=log,
                stderr=stderr,
                pass_fds=(request_fd, outcome_fd, lock_fd),
                start_new_session=True,
                shell=False,
            )
            worker.close()
            try:
                cancelled = _wait_for_worker(process, controller, request, timeout, deadline, interrupted)
                status = process.wait()
            except CommandCleanupError:
                raise
            except OSError as error:
                raise CommandCleanupError(
                    f"Could not confirm the command supervisor stopped: {error}."
                ) from error
            if status == -SIGINT and cancelled and not _target_published(scratch):
                raise KeyboardInterrupt
            outcome.seek(0)
            try:
                kind, value = cast(_SupervisorReply, load_reply(outcome))
            except JSONDecodeError as error:
                raise CommandCleanupError(
                    f"Command supervisor exited with status {status}; "
                    "could not confirm its process group stopped."
                ) from error
            if kind == "exit":
                completed = True
                return cast(int, value)
            if kind == "cleanup":
                raise CommandCleanupError(cast(str, value))
            if kind == "prerequisite":
                from reel.channel import StagePrerequisiteError

                raise StagePrerequisiteError(cast(str, value))
            if kind == "oserror":
                raise OSError(*cast(tuple[int | None, str, str | None], value))
            if kind == "timeout":
                raise TimeoutExpired(executable, timeout)
            if kind == "completed-interrupt":
                raise CompletedCommandInterrupt
            if kind == "interrupt":
                raise KeyboardInterrupt
            raise CommandCleanupError(
                "Invalid command supervisor reply; could not confirm its process group stopped."
            )
    except KeyboardInterrupt as error:
        if completed:
            raise CompletedCommandInterrupt from error
        raise


def _wait_for_worker(
    process: Popen[bytes],
    controller: socket,
    request: bytes,
    timeout: float,
    deadline: float,
    interrupted: Callable[[], bool],
) -> bool:
    if sys.platform == "darwin":
        probe = _darwin_exit_probe(process.pid)
    else:

        def probe() -> bool:
            return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None

    cleanup_deadline = deadline + COMMAND_CLEANUP_SECONDS
    pending: memoryview[int] | None = memoryview(request)
    cancelled = accepted = False
    while not probe():
        if not cancelled and not accepted and interrupted():
            cancelled = True
            cleanup_deadline = min(cleanup_deadline, monotonic() + COMMAND_CLEANUP_SECONDS)
            _interrupt_worker(process.pid)
        remaining = cleanup_deadline - monotonic()
        if remaining <= 0:
            if not cancelled and not accepted:
                _interrupt_worker(process.pid)
            reason = "was interrupted" if cancelled else f"timed out after {timeout:g} seconds"
            raise CommandCleanupError(
                f"Command {reason}; could not confirm its process group stopped: "
                f"cleanup deadline of {COMMAND_CLEANUP_SECONDS:g} seconds expired."
            )
        if not cancelled and not accepted:
            if pending is not None:
                previous = pending
                pending = _send_command_request(controller, previous, finish=False)
                if pending is not previous:
                    continue
            else:
                try:
                    ready = controller.recv(1)
                except BlockingIOError:
                    ready = b""
                if ready == _DARWIN_EXIT_READY and not interrupted():
                    # This is the CLI's completion decision: the leader has
                    # exited but the worker still holds it until this ACK.
                    controller.sendall(_DARWIN_EXIT_ACCEPTED, MSG_NOSIGNAL)
                    accepted = True
        sleep(min(0.01, remaining))
    return cancelled


def _interrupt_worker(pid: int) -> None:
    # This trusted child does not exec again. It is still unreaped.
    try:
        os.kill(pid, SIGINT)
    except ProcessLookupError:
        pass


def _darwin_exit_probe(pid: int) -> Callable[[], bool]:
    # CPython does not expose waitid on macOS. The 64-bit Darwin siginfo_t
    # is 104 bytes with si_pid at offset 12.
    layout = Struct("=12xi88x")
    info = create_string_buffer(layout.size)
    native_waitid = CDLL(None, use_errno=True).waitid
    native_waitid.argtypes = [c_int, c_int, c_void_p, c_int]
    darwin_pid, options = 1, 0x04 | 0x01 | 0x20  # P_PID, WEXITED | WNOHANG | WNOWAIT

    def exited() -> bool:
        if native_waitid(darwin_pid, pid, info, options) == -1:
            error = get_errno()
            if error == EINTR:
                return False
            raise OSError(error, strerror(error))
        (reported_pid,) = layout.unpack(info)
        return int(reported_pid) == pid

    return exited


def stop_process_group(process: Popen[bytes] | Popen[str]) -> None:
    try:
        killpg(process.pid, SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _stop_command_group(
    process: Popen[bytes], record_signal: Callable[[], None], namespace: str, *, agent: bool
) -> None:
    deadline = monotonic() + COMMAND_CLEANUP_SECONDS
    signalled = False
    while monotonic() < deadline:
        try:
            killpg(process.pid, SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can return EPERM when the group only has zombies.
            if sys.platform != "darwin":
                raise
        else:
            if not signalled:
                signalled = True
                if sys.platform == "linux":
                    record_signal()
        # Probe before reaping the leader so its PID still pins the PGID.
        if monotonic() >= deadline:
            raise TimeoutExpired(process.args, COMMAND_CLEANUP_SECONDS)
        if sys.platform == "linux":
            # Even opening a PID's stat can stall. A late or failed observer
            # cannot release the journal or extend the shared cleanup deadline.
            drained = signalled and _linux_evidence(process.pid, namespace, "killed", deadline) == b"drained"
        elif agent and sys.platform == "darwin":
            drained = _darwin_session_drained(process.pid)
        else:
            drained = _command_group_is_drained(process.pid)
        if drained and monotonic() < deadline:
            process.wait(timeout=max(0.0, deadline - monotonic()))
            return
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutExpired(process.args, COMMAND_CLEANUP_SECONDS)
        # A concurrent fork can miss the first signal on macOS.
        sleep(min(0.01, remaining))
    raise TimeoutExpired(process.args, COMMAND_CLEANUP_SECONDS)


def command_pid_namespace() -> str:
    """Identify the Linux PID namespace that assigns command group IDs."""
    if sys.platform != "linux":
        return "-"
    identity = os.stat("/proc/self/ns/pid")
    return f"{identity.st_dev}:{identity.st_ino}"


def _start_ticks(value: bytes) -> int:
    if not re.fullmatch(rb"[1-9][0-9]{0,19}", value) or int(value) >= 2**64:
        raise ValueError("Invalid command start ticks.")
    return int(value)


@dataclass(frozen=True)
class CommandGeneration:
    namespace: str
    boot: bytes
    start_ticks: int

    def encode(self) -> bytes:
        return b"v1:" + self.boot + b":" + str(self.start_ticks).encode("ascii")

    @classmethod
    def parse(cls, namespace: bytes, token: bytes) -> CommandGeneration:
        version, _, rest = token.partition(b":")
        boot, _, ticks = rest.partition(b":")
        if version != b"v1" or not re.fullmatch(rb"[0-9]+:[0-9]+", namespace) or not _BOOT_ID.fullmatch(boot):
            raise ValueError("Invalid Linux command generation.")
        return cls(namespace.decode("ascii"), boot, _start_ticks(ticks))


_BOOT_ID = re.compile(rb"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _mount_id(libc: CDLL, fd: int, *, legacy_root: int | None = None) -> int:
    # Linux statx(AT_EMPTY_PATH) identifies the actual open file, even if
    # a covering mount disappears before the next mountinfo observation.
    statx = getattr(libc, "statx", None)
    if statx is not None:
        result = create_string_buffer(256)
        at_empty_path, statx_mnt_id = 0x1000, 0x1000
        if statx(fd, b"", at_empty_path, statx_mnt_id, result) == 0:
            # include/uapi/linux/stat.h: stx_mask at 0, stx_mnt_id at 0x90.
            mask, mount = Struct("=I140xQ").unpack_from(result)
            if mask & statx_mnt_id:
                return int(mount)
    if legacy_root is None:
        raise OSError("Mount identity unavailable")

    # Linux 5.6/5.7 has openat2 but not STATX_MNT_ID. Only trust fdinfo
    # reached directly from the pinned procfs mount: st_dev cannot distinguish
    # a bind-mounted substitute. No fallback if the kernel denies this proof.
    syscall = getattr(libc, "syscall", None)
    if syscall is None:
        raise OSError("Cannot verify fdinfo provenance")
    # SYS_openat2 is 437 on the two ABIs admitted by _observe_procfs.
    resolve_no_xdev, resolve_no_symlinks, resolve_beneath = 0x01, 0x04, 0x08
    how = Struct("=QQQ").pack(
        os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC,
        0,
        resolve_no_xdev | resolve_no_symlinks | resolve_beneath,
    )
    path = f"{os.getpid()}/fdinfo/{fd}".encode("ascii")
    info = int(syscall(437, legacy_root, path, how, len(how)))
    if info < 0:
        raise OSError("Cannot verify fdinfo provenance")
    try:
        target = os.fstat(fd)
        device = os.fstat(legacy_root).st_dev
        if target.st_dev != device or os.fstat(info).st_dev != device:
            raise OSError("Invalid procfs fdinfo source")
        data = os.read(info, 4096)
    finally:
        os.close(info)
    ids = re.findall(rb"^mnt_id:[ \t]*([1-9][0-9]*)$", data, re.MULTILINE)
    inodes = re.findall(rb"^ino:[ \t]*([0-9]+)$", data, re.MULTILINE)
    if (
        len(data) == 4096
        or not data.endswith(b"\n")
        or len(ids) != 1
        or (inodes and inodes != [str(target.st_ino).encode()])
    ):
        raise OSError("Invalid procfs descriptor identity")
    return int(ids[0])


_GENERATION_WORKER = """\
import sys
sys.path.insert(0, sys.argv[1])
from reel import stage_environment

evidence = stage_environment._observe_procfs(int(sys.argv[3]), sys.argv[4], sys.argv[5])
if evidence is not None:
    sys.stdout.buffer.write(evidence)
"""


def _command_generation(pgid: int, namespace: str, deadline: float | None = None) -> CommandGeneration | None:
    evidence = _linux_evidence(pgid, namespace, "generation", deadline)
    if evidence is None:
        return None
    try:
        return CommandGeneration.parse(namespace.encode("ascii"), evidence)
    except ValueError:
        return None


def _linux_evidence(pgid: int, namespace: str, query: str, deadline: float | None = None) -> bytes | None:
    if sys.platform != "linux" or get_native_id() != os.getpid():
        return None
    # Even O_PATH followed by statx can stall on a transient FUSE overmount.
    # Isolate *all* optional procfs I/O. Never pass the video/pack locks or
    # bootstrap socket, or wait for a stuck observer's teardown.
    now = monotonic()
    until = now + 1.0
    if deadline is not None:
        if deadline <= now:
            return None
        until = min(until, now + (deadline - now) / 2)

    # Popen waits for exec before returning a handle. Keep that handshake
    # off the lock owner as well as bounding the worker's own I/O. The
    # launcher owns any late child; its result cannot change the journal.
    finished = Event()
    result: bytes | None = None

    def observe() -> None:
        nonlocal result
        try:
            result = _run_procfs_observer(pgid, namespace, query, until)
        finally:
            finished.set()

    try:
        Thread(target=observe, daemon=True).start()
    except (OSError, RuntimeError):
        return None
    if not finished.wait(max(0.0, until - monotonic())) or monotonic() >= until:
        return None
    return result


def _run_procfs_observer(pgid: int, namespace: str, query: str, until: float) -> bytes | None:
    # Use only the absolute import path already supplied by Python. Resolving
    # symlinks here could itself stall on the module's backing filesystem.
    module = Path(__file__)
    if get_native_id() == os.getpid() or not module.is_absolute() or monotonic() >= until:
        return None
    try:
        # Only the disposable launcher thread may do this. close_fds runs
        # *after* fork and may block on /proc/self/fd. Give the launcher an
        # empty private FD table first, so even a stalled pre-exec child
        # cannot hold the owner's locks or keep a bootstrap socket alive.
        close_range = getattr(CDLL(None), "close_range", None)
        close_range_unshare = 1 << 1
        if close_range is None or close_range(0, c_uint(-1), close_range_unshare) != 0:
            # A sandbox may terminate the caller of statx or openat2. Never
            # substitute a thread in the lock owner for an isolated observer.
            return None
        # Reserve stdio in the private table; the kernel drops it on thread exit.
        for expected in range(3):
            if os.open(os.devnull, os.O_RDWR) != expected:
                return None
        if monotonic() >= until:
            return None
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                "-c",
                _GENERATION_WORKER,
                str(module.parents[1]),
                "--",
                str(pgid),
                namespace,
                query,
            ],
            env=_bootstrap_environment(),
            stdin=DEVNULL,
            stdout=subprocess.PIPE,
            stderr=DEVNULL,
            close_fds=True,
            start_new_session=True,
            shell=False,
        )
        try:
            output, _ = process.communicate(timeout=max(0.0, until - monotonic()))
        except (TimeoutExpired, KeyboardInterrupt, OSError) as error:
            process.kill()
            if isinstance(error, KeyboardInterrupt):
                raise
            return None
        finally:
            # Only this disposable daemon waits past the evidence deadline.
            # If it exited first, Linux would reparent its delayed observer
            # to the main thread, making __WNOTHREAD wait for it at shutdown.
            try:
                if process.stdout is not None:
                    process.stdout.close()
            finally:
                process.wait()
        if process.returncode != 0 or not output:
            return None
        return output
    except (OSError, ValueError):
        return None


def _observe_procfs(pgid: int, namespace: str, query: str) -> bytes | None:
    # Only use the verified 64-bit Linux statfs/statx layouts.
    if sizeof(c_void_p) != 8 or os.uname().machine not in {"x86_64", "aarch64"}:
        return None
    if get_native_id() != os.getpid():
        return None
    if command_pid_namespace() != namespace:
        return None
    root = os.open("/proc", os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return _read_procfs(root, pgid, namespace, query)
    finally:
        os.close(root)


def _read_procfs(root: int, pgid: int, namespace: str, query: str) -> bytes | None:
    # Verify the root independently of the mountinfo file we are about to trust.
    libc = CDLL(None)
    filesystem = create_string_buffer(256)
    fstatfs = getattr(libc, "fstatfs", None)
    path_only = getattr(os, "O_PATH", 0)
    if not path_only or fstatfs is None or fstatfs(root, filesystem) != 0:
        return None
    if Struct("@l").unpack_from(filesystem)[0] != 0x9FA0:
        return None
    legacy_root = root if query == "killed" else None
    mount = _mount_id(libc, root, legacy_root=legacy_root)

    def verified_open(path: str, flags: int, parent: int) -> int:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if _mount_id(libc, fd, legacy_root=legacy_root) != mount:
                raise OSError("Evidence is on another mount")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def read(path: str, parent: int) -> bytes:
        fd = verified_open(path, os.O_RDONLY, parent)
        try:
            data = os.read(fd, 4096)
            if len(data) == 4096 or not data.endswith(b"\n"):
                raise ValueError("Incomplete procfs record")
            return data[:-1]
        finally:
            os.close(fd)

    def link(name: str, parent: int) -> str:
        # O_PATH | O_NOFOLLOW pins the procfs symlink, not its nsfs target.
        fd = verified_open(name, path_only, parent)
        try:
            return os.readlink("", dir_fd=fd)
        finally:
            os.close(fd)

    # Pin every directory before descending. A transient covering directory
    # could otherwise redirect an intermediate lookup back onto this mount.
    with ExitStack() as stack:

        def directory(name: str, parent: int) -> int:
            fd = verified_open(name, path_only | os.O_DIRECTORY, parent)
            stack.callback(os.close, fd)
            return fd

        pid_name = str(os.getpid())
        if link("self", root) != pid_name:
            return None
        reader = directory(pid_name, root)

        def reader_open(path: str, flags: int) -> int:
            return verified_open(path.removeprefix("/proc/self/"), flags, reader)

        if _require_visible_procfs(reader_open, generation=query == "generation") != str(mount):
            return None
        namespaces = directory("ns", reader)
        if link("pid", namespaces) != f"pid:[{namespace.partition(':')[2]}]":
            return None
        if query in ("session", "killed"):
            if _linux_drained(pgid, root, verified_open, read, group_killed=query == "killed"):
                if _require_visible_procfs(reader_open, generation=False) == str(mount):
                    return b"drained"
            return None
        # stat uses the reader's clock; timens_offsets describes its children.
        if link("time", namespaces) != link("time_for_children", namespaces):
            return None
        offsets = [line.split() for line in read("timens_offsets", reader).splitlines()]
        if [row for row in offsets if row[:1] == [b"boottime"]] != [[b"boottime", b"0", b"0"]]:
            return None
        parent = root
        for part in ("sys", "kernel", "random"):
            parent = directory(part, parent)
        boot = read("boot_id", parent)
        if not _BOOT_ID.fullmatch(boot):
            return None
        stat = read("stat", directory(str(pgid), root))
        if _require_visible_procfs(reader_open) != str(mount):
            return None
    pid = str(pgid).encode("ascii")
    # comm may itself contain ')' and newlines. Fields 5, 6 and 22 follow
    # state (field 3). setsid made this command both group and session leader.
    fields = stat.rpartition(b") ")[2].split(maxsplit=20)
    if not stat.startswith(pid + b" (") or len(fields) < 21 or fields[2] != pid or fields[3] != pid:
        return None
    return CommandGeneration(namespace, boot, _start_ticks(fields[19])).encode()


def command_group_is_drained(
    pgid: int,
    *,
    signalled: bool = True,
    generation: CommandGeneration | None = None,
    namespace: str,
    agent: bool,
    darwin_id: int | None = None,
) -> bool:
    """Passively confirm that a command group has no live members."""
    if sys.platform == "linux" and agent:
        # Neither ESRCH for the original group nor a recorded group kill
        # excludes another group in the same session. A newer session leader
        # proves reuse; otherwise require a stable scan of the whole session.
        if generation is not None and _linux_session_replaced(pgid, generation):
            return True
        return _linux_evidence(pgid, namespace, "session") == b"drained"
    if sys.platform != "darwin":
        if _command_group_is_drained(pgid, signalled=signalled, generation=generation):
            return True
        return (
            sys.platform == "linux" and signalled and _linux_evidence(pgid, namespace, "killed") == b"drained"
        )
    # Recovery cannot safely signal a recorded PGID, and the passive native
    # query can also block in proc_find. Do not wait on its teardown.
    process = subprocess.Popen(
        _worker_args("probe", str(pgid), str(darwin_id or 0), str(int(agent))),
        env=_bootstrap_environment(),
        stdin=DEVNULL,
        stdout=DEVNULL,
        stderr=DEVNULL,
        start_new_session=True,
        shell=False,
    )
    try:
        result = process.wait(timeout=COMMAND_CLEANUP_SECONDS)
    except (KeyboardInterrupt, TimeoutExpired) as error:
        process.kill()
        if isinstance(error, KeyboardInterrupt):
            raise
        raise OSError(
            f"Command group probe deadline of {COMMAND_CLEANUP_SECONDS:g} seconds expired."
        ) from error
    if result not in (0, _DARWIN_PROBE_LIVE):
        raise OSError("Could not inspect the previous command group.")
    return result == 0


def _command_group_is_drained(
    pgid: int, *, signalled: bool = True, generation: CommandGeneration | None = None
) -> bool:
    try:
        # The kernel can confirm a missing group even if procfs is restricted.
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        if sys.platform == "linux" and not signalled:
            return False
    if sys.platform == "linux":
        return generation is not None and _linux_session_replaced(pgid, generation)
    return not _group_has_live_processes(pgid)


def _linux_session_replaced(pgid: int, generation: CommandGeneration) -> bool:
    # Linux retains the PID allocation while any old session member remains.
    # Nonleader exec preserves leader start_boottime (fs/exec.c, de_thread).
    current = _command_generation(pgid, generation.namespace)
    return (
        current is not None
        and current.boot == generation.boot
        and current.start_ticks > generation.start_ticks
    )


def _group_has_live_processes(pgid: int) -> bool:
    if sys.platform == "darwin":
        return _darwin_group_has_live_processes(pgid)
    processes = run(
        ["/bin/ps", "-A", "-o", "pgid=", "-o", "stat="],
        env={"LC_ALL": "C"},
        stdin=DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        shell=False,
    )
    group = str(pgid)
    return any(
        process_group == group and not state.startswith("Z")
        for process_group, state in map(str.split, processes.stdout.splitlines())
    )


def _require_visible_procfs(
    opener: Callable[[str, int], int] | None = None, *, generation: bool = True
) -> str:
    # A hidden process need not appear in a /proc directory scan at all.
    # Reject restricted views even when this caller can still see itself.
    roots: dict[str, tuple[str, str]] = {}
    covered_roots: set[str] = set()
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape", opener=opener) as mounts:
        for line in mounts:
            mount, _, filesystem = line.partition(" - ")
            fields = mount.split()
            path = fields[4]
            if path == "/proc":
                roots[fields[0]] = (fields[3], filesystem)
                # In a mount stack the lower mount is the parent of the
                # mount above it; only the topmost mount is visible.
                covered_roots.add(fields[1])
            # Only generation evidence reads the boot ID and time namespace.
            # Containers often mount /proc/sys read-only over the procfs root.
            elif (
                generation
                and opener is not None
                and path
                in {
                    "/proc/sys",
                    "/proc/sys/kernel",
                    "/proc/sys/kernel/random",
                    "/proc/sys/kernel/random/boot_id",
                    "/proc/self/ns/time",
                    "/proc/self/ns/time_for_children",
                    "/proc/self/timens_offsets",
                }
            ):
                break
            elif path in {
                "/proc/self",
                "/proc/self/mountinfo",
                "/proc/self/ns",
                "/proc/self/ns/pid",
                "/proc/self/status",
            } or (path.startswith("/proc/") and path[6:].partition("/")[0].isdecimal()):
                # A mount over a PID or one of its children can hide its stat.
                break
        else:
            visible_roots = roots.keys() - covered_roots
            if len(visible_roots) == 1:
                (mount_id,) = visible_roots
                root, filesystem = roots[mount_id]
                kind, _, options = filesystem.split()
                if (
                    root == "/"
                    and kind == "proc"
                    and not any(
                        option.startswith("hidepid=") and option not in {"hidepid=0", "hidepid=off"}
                        for option in options.split(",")
                    )
                ):
                    with open(
                        "/proc/self/status", encoding="utf-8", errors="surrogateescape", opener=opener
                    ) as status:
                        for line in status:
                            if line.startswith("NSpid:"):
                                # More than one PID means /proc belongs to an ancestor namespace.
                                if line.split()[1:] == [str(os.getpid())]:
                                    return mount_id
                                break
    raise OSError("Command supervision requires unrestricted /proc in the current PID namespace.")


def _linux_drained(
    pgid: int,
    root: int,
    verified_open: Callable[[str, int, int], int],
    read: Callable[[str, int], bytes],
    *,
    group_killed: bool,
) -> bool:
    # A fork can escape a passive scan. Require a fork-free interval on the
    # same pinned procfs as the PID directories. Missing counters, overmounts
    # and stalled reads yield no evidence, never permission to delete.
    def forks() -> int:
        with os.fdopen(verified_open("stat", os.O_RDONLY, root), "rb") as stats:
            for line in stats:
                if line.startswith(b"processes "):
                    return int(line.split()[1])
        raise OSError("Cannot verify the kernel fork count.")

    session = str(pgid).encode()
    identity = os.getpgid if group_killed else os.getsid
    for _ in range(3):
        # A successful Linux group kill serializes with fork publication.
        before = None if group_killed else forks()
        os.lseek(root, 0, os.SEEK_SET)
        with os.scandir(root) as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                try:
                    if identity(int(entry.name)) != pgid:
                        continue
                except ProcessLookupError:
                    continue
                member = verified_open(entry.name, os.O_RDONLY | os.O_DIRECTORY, root)
                try:
                    fields = read("stat", member).rpartition(b") ")[2].split(maxsplit=18)
                finally:
                    os.close(member)
                # A zombie leader can have live threads. A live sibling in
                # another group in the same session can still join this one.
                if len(fields) < 18 or fields[3] != session or fields[0] != b"Z" or fields[17] != b"1":
                    return False
        # A stable empty session is as conclusive as one containing only
        # single-threaded zombies, even if the original leader was reaped.
        if group_killed or before == forks():
            return True
    return False


# XNU proc_bsdshortinfo.pbsi_status and proc_uniqidentifierinfo.p_uniqueid.
_DARWIN_SHORT_BSD_INFO = Struct("=12xI48x")
_DARWIN_UNIQUE_ID_INFO = Struct("=16xQ32x")
_DARWIN_SHORT_BSD_INFO_FLAVOR = 13
_DARWIN_UNIQUE_ID_INFO_FLAVOR = 17
_DARWIN_ZOMBIE = 5


@cache
def _darwin_libproc() -> CDLL:
    libproc = CDLL("/usr/lib/libproc.dylib", use_errno=True)
    libproc.proc_listallpids.argtypes = [c_void_p, c_int]
    libproc.proc_listpgrppids.argtypes = [c_int, c_void_p, c_int]
    libproc.proc_pidinfo.argtypes = [c_int, c_int, c_uint64, c_void_p, c_int]
    return libproc


def _darwin_group_members(pgid: int | None) -> list[int]:
    """Return one libproc snapshot; None selects all processes across groups."""
    libproc = _darwin_libproc()
    capacity = 16 if pgid is not None else 1024
    while True:
        pids = (c_int * capacity)()
        set_errno(0)
        if pgid is None:
            count = libproc.proc_listallpids(pids, sizeof(pids))
        else:
            count = libproc.proc_listpgrppids(pgid, pids, sizeof(pids))
        if error := get_errno():
            raise OSError(error, strerror(error))
        if count < 0:
            raise OSError("Cannot enumerate Darwin processes.")
        if count < capacity:
            return pids[:count]
        capacity *= 2


def _darwin_unique_id(pid: int) -> int | None:
    info = create_string_buffer(_DARWIN_UNIQUE_ID_INFO.size)
    # arg=1 includes zombies. The unique ID survives exec, unlike the PID version.
    if _darwin_libproc().proc_pidinfo(pid, _DARWIN_UNIQUE_ID_INFO_FLAVOR, 1, info, len(info)) != len(info):
        return None
    (identity,) = _DARWIN_UNIQUE_ID_INFO.unpack(info)
    return int(identity)


def _darwin_session_replaced(pgid: int, recorded: int) -> bool:
    # A missing leader does not imply its children are gone. A different
    # group leader proves reuse, including a job in an existing session.
    current = _darwin_unique_id(pgid)
    if not current or current == recorded:
        return False
    try:
        return os.getpgid(pgid) == pgid and _darwin_unique_id(pgid) == current
    except ProcessLookupError:
        return False


def _darwin_session_drained(sid: int) -> bool:
    # libproc lists groups, not sessions. A group can disappear while a
    # helper in another group keeps the session alive. Classify identities
    # before the final snapshot: no existing process can join this session
    # from outside it, and zombies cannot fork. A new or recycled PID in the
    # final snapshot needs another pass, not an assumption about its parent.
    for _ in range(3):
        safe = {}
        for pid in _darwin_group_members(None):
            if pid <= 0:
                continue
            identity = _darwin_unique_id(pid)
            if not identity:
                continue
            try:
                outside = os.getsid(pid) != sid
            except ProcessLookupError:
                outside = False
            if not outside and not _darwin_is_zombie(pid):
                continue
            if _darwin_unique_id(pid) == identity:
                safe[pid] = identity
        snapshot = _darwin_group_members(None)
        if os.getpid() in snapshot and all(
            pid in safe and _darwin_unique_id(pid) == safe[pid] for pid in snapshot if pid > 0
        ):
            return True
    return False


def _darwin_is_zombie(pid: int) -> bool:
    info = create_string_buffer(_DARWIN_SHORT_BSD_INFO.size)
    if _darwin_libproc().proc_pidinfo(pid, _DARWIN_SHORT_BSD_INFO_FLAVOR, 1, info, len(info)) != len(info):
        return False
    (status,) = _DARWIN_SHORT_BSD_INFO.unpack(info)
    return bool(status == _DARWIN_ZOMBIE)


def _darwin_group_has_live_processes(pgid: int) -> bool:
    def zombie_id(pid: int) -> int | None:
        # These two flavors work across effective UIDs. Bracket the separate
        # status lookup with identity checks to reject a recycled PID.
        identity = _darwin_unique_id(pid)
        if identity is None or not _darwin_is_zombie(pid):
            return None
        return identity if _darwin_unique_id(pid) == identity else None

    zombies: dict[int, int] = {}
    for pid in _darwin_group_members(pgid):
        if (identity := zombie_id(pid)) is None:
            return True
        zombies[pid] = identity
    # Unlike ps, libproc's group scan includes published SIDL processes. An
    # unpublished fork still has a non-zombie parent; once a parent is a
    # zombie it can neither publish more children nor release more resources.
    # Verify the final snapshot contains only processes already known dead.
    # Recheck identities so a recycled PID cannot stand in for an old zombie.
    return any(pid not in zombies or zombie_id(pid) != zombies[pid] for pid in _darwin_group_members(pgid))


def _interrupt(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


@contextmanager
def interrupt_on_termination(
    handler: Callable[[int, FrameType | None], None] = _interrupt,
) -> Iterator[None]:
    # Only replace the defaults owned by the CLI, not embedded callers' handlers.
    if current_thread() is not main_thread():
        yield
        return
    handle_term = getsignal(SIGTERM) == SIG_DFL
    handle_int = getsignal(SIGINT) is default_int_handler
    try:
        if handle_term:
            signal(SIGTERM, handler)
        if handle_int:
            signal(SIGINT, handler)
        yield
    finally:
        if handle_int:
            signal(SIGINT, default_int_handler)
        if handle_term:
            signal(SIGTERM, SIG_DFL)


def require_outside_stage(action: str) -> None:
    if environ.get(IN_STAGE_ENV) == "1":
        from reel.channel import ReelError

        raise ReelError(f"{action} from inside a Reel stage.")
