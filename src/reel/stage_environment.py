from os import environ

from reel.channel import ReelError

IN_STAGE_ENV = "REEL_IN_STAGE"


def require_outside_stage(action: str) -> None:
    if environ.get(IN_STAGE_ENV) == "1":
        raise ReelError(f"{action} from inside a Reel stage.")
