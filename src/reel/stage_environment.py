from collections.abc import Callable, Iterator
from contextlib import contextmanager
from os import environ, killpg
from signal import SIG_DFL, SIGINT, SIGKILL, SIGTERM, default_int_handler, getsignal, signal
from subprocess import Popen
from threading import current_thread, main_thread
from types import FrameType

from reel.channel import ReelError

IN_STAGE_ENV = "REEL_IN_STAGE"


def stop_process_group(process: Popen[bytes] | Popen[str]) -> None:
    try:
        killpg(process.pid, SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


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
        raise ReelError(f"{action} from inside a Reel stage.")
