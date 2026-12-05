from importlib.resources import as_file, files
from pathlib import Path
from shutil import copytree
from subprocess import CalledProcessError, run
from typing import Annotated

from pydantic import StringConstraints, TypeAdapter, ValidationError

Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
G1Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
NAME_ADAPTER = TypeAdapter(Name)


class ReelError(Exception):
    """A harness error that should be reported to the channel owner."""


def validate_name(name: str, kind: str) -> None:
    try:
        NAME_ADAPTER.validate_python(name)
    except ValidationError as error:
        raise ReelError(
            f"Invalid {kind} name {name!r}. Start with a lowercase letter or number, "
            "then use lowercase letters, numbers, dashes and underscores."
        ) from error


def init_channel(root: Path, pack: str | None = None) -> None:
    root = root.resolve()
    resources = files("reel")
    resource = None
    if pack is not None:
        validate_name(pack, "pack")
        resource = resources.joinpath("packs", pack)
        if not resource.is_dir():
            raise ReelError(f"Pack {pack!r} does not ship with the kit.")
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ReelError(f"Channel directory is not empty: {root}")

    try:
        run(["git", "init", "--quiet"], cwd=root, check=True, capture_output=True, text=True)
    except CalledProcessError as error:
        raise ReelError(f"Could not initialize channel git repository: {error.stderr.strip()}") from error

    identity = f"# {root.name}\n\nDescribe your channel here.\n"
    (root / "channel.md").write_text(identity, encoding="utf-8")
    (root / "channel.yaml").write_text("max_retries: 2\n", encoding="utf-8")
    positioning = root / "g1"
    positioning.mkdir()
    template = resources.joinpath("templates", "positioning.yaml")
    (positioning / "positioning.yaml").write_bytes(template.read_bytes())
    if resource is not None:
        with as_file(resource) as source:
            copytree(source, root / "packs" / resource.name)


def find_channel() -> Path:
    cwd = Path.cwd()
    for root in (cwd, *cwd.parents):
        if (root / "channel.yaml").is_file():
            return root
    raise ReelError("No channel.yaml found. Run this command in a channel created by reel init.")
