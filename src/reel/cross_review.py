"""Give a review stage its own copies of what it judges (ADR-0017).

A reviewer runs in a fresh scratch directory and reads copies of the artifacts
in its `needs`, the brief and its pack files (prompt aside, the rubric). It never
receives the maker's log, `BLOCKED.md` or reasoning. Under ADR-0002 this is
isolation by what the harness passes; the artifact guard (integrity.py) still
verifies afterwards that the official artifacts were left alone.
"""

from dataclasses import dataclass
from pathlib import Path

from reel.channel import ReelError
from reel.integrity import ArtifactCopy, DirectoryCopy, read_copy, write_copy
from reel.pipeline import BLOCKED_FILENAME, relative_path


@dataclass(frozen=True)
class ReviewerInputs:
    artifacts: dict[str, Path]
    used_files: dict[str, Path]


def reject_logs_and_blockers(name: str, copy: ArtifactCopy, entry: str) -> None:
    lowered = entry.casefold()
    if lowered == BLOCKED_FILENAME.casefold() or lowered.endswith(".log"):
        raise ReelError(f"Review input {name!r} contains a log or {BLOCKED_FILENAME}: {entry}.")
    if isinstance(copy, DirectoryCopy):
        for child_name, child in copy.entries.items():
            reject_logs_and_blockers(name, child, child_name)


def copy_reviewer_inputs(
    scratch: Path, artifacts: dict[str, Path], used_files: dict[str, Path]
) -> ReviewerInputs:
    """Copy inputs under `scratch/inputs/<artifact>/` and pack files under `scratch/pack/`."""
    copied_artifacts = {}
    for name, source in artifacts.items():
        copy = read_copy(source)
        reject_logs_and_blockers(name, copy, source.name)
        target = scratch / "inputs" / name / source.name
        target.parent.mkdir(parents=True)
        write_copy(copy, target)
        copied_artifacts[name] = target
    copied_files = {}
    for name, source in used_files.items():
        target = scratch / "pack" / relative_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        write_copy(read_copy(source), target)
        copied_files[name] = target
    return ReviewerInputs(copied_artifacts, copied_files)
