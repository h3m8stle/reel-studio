from importlib.resources import files
from os import O_DIRECTORY, O_NOFOLLOW, O_RDONLY
from os import open as open_fd
from pathlib import Path
from stat import S_ISREG
from subprocess import CalledProcessError, run
from typing import Annotated

from pydantic import StringConstraints, TypeAdapter, ValidationError

Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
G1Revision = Sha256Hex
NAME_ADAPTER = TypeAdapter(Name)


class ReelError(Exception):
    """A harness error that should be reported to the channel owner."""


class StagePrerequisiteError(ReelError):
    """A stage is blocked before attempting execution."""


def validate_name(name: str, kind: str) -> None:
    try:
        NAME_ADAPTER.validate_python(name)
    except ValidationError as error:
        raise ReelError(
            f"Invalid {kind} name {name!r}. Start with a lowercase letter or number, "
            "then use lowercase letters, numbers, dashes and underscores."
        ) from error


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


def open_directory_nofollow(path: Path, description: str) -> int:
    try:
        return open_fd(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    except OSError as error:
        raise ReelError(f"{description} must be an actual directory: {path}.") from error


def init_channel(root: Path, pack: str | None = None) -> None:
    root = root.resolve()
    if pack is not None:
        from reel.pack import add_pack, verify_kit_pack

        verify_kit_pack(pack)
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
    template = files("reel").joinpath("templates", "positioning.yaml")
    (positioning / "positioning.yaml").write_bytes(template.read_bytes())
    if pack is not None:
        add_pack(root, pack)


def containing_channel(directory: Path) -> Path | None:
    for root in (directory, *directory.parents):
        if (root / "channel.yaml").is_file():
            return root
    return None


def find_channel() -> Path:
    root = containing_channel(Path.cwd())
    if root is None:
        raise ReelError("No channel.yaml found. Run this command in a channel created by reel init.")
    return root
