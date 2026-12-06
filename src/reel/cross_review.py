"""Cross-review: a second agent reviews what a stage made before its gate (ADR-0017).

A reviewer runs in a fresh scratch directory and reads copies of the artifacts
in its `needs`, the brief and its pack files (prompt aside, the rubric). It never
receives the maker's log, `BLOCKED.md` or reasoning. Under ADR-0002 this is
isolation by what the harness passes; the artifact guard (integrity.py) still
verifies afterwards that the official artifacts were left alone.

The reviewer writes defects to `review.json`; it has no verdict field. Code
validates the file, computes the verdict and decides whether the maker runs
again or the gate opens with a reason.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
from pathlib import Path
from typing import Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from reel.channel import ReelError
from reel.gates import CrossReviewState, Escalation
from reel.integrity import ArtifactCopy, DirectoryCopy, read_copy, write_copy
from reel.pipeline import BLOCKED_FILENAME, RubricSeverities, Severity, relative_path

# Defaults to tune on real Shorts; making them channel settings needs the owner's approval.
MAX_REVIEWS = 5
# A round is one maker run caused by a review: at most four reruns for five reviews.
MAX_ROUNDS = MAX_REVIEWS - 1
# All agent runs of a gate cycle, retries included.
MAX_RUNS = 12

SEVERITY_RANK: dict[Severity, int] = {"minor": 0, "major": 1, "blocker": 2}
NON_BLANK = {"type": "string", "pattern": "\\S"}
REVIEW_SCHEMA: dict[str, object] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["defects"],
    "properties": {
        "defects": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "location", "excerpt", "suggestion", "target"],
                "properties": {
                    "code": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]*$"},
                    "severity": {"enum": list(SEVERITY_RANK)},
                    "location": NON_BLANK,
                    "excerpt": NON_BLANK,
                    "suggestion": NON_BLANK,
                    "target": NON_BLANK,
                    "status": {"enum": ["open", "resolved"]},
                },
            },
        },
        "cannot_judge": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["item", "reason"],
                "properties": {"item": NON_BLANK, "reason": NON_BLANK},
            },
        },
    },
}
REVIEW_VALIDATOR = Draft202012Validator(REVIEW_SCHEMA)


class InvalidReviewError(ReelError):
    """The review file does not satisfy the cross-review contract."""


def normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


@dataclass(frozen=True)
class Defect:
    code: str
    severity: Severity
    location: str
    excerpt: str
    suggestion: str
    target: str
    status: Literal["open", "resolved"] = "open"

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.code, normalize_whitespace(self.excerpt), self.target

    @property
    def blocking(self) -> bool:
        return self.status == "open" and self.severity != "minor"

    def as_json(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "location": self.location,
            "excerpt": self.excerpt,
            "suggestion": self.suggestion,
            "target": self.target,
            "status": self.status,
        }


@dataclass(frozen=True)
class Review:
    defects: tuple[Defect, ...]
    cannot_judge: tuple[str, ...]

    @property
    def open_defects(self) -> tuple[Defect, ...]:
        return tuple(defect for defect in self.defects if defect.status == "open")

    @property
    def blocking(self) -> tuple[Defect, ...]:
        return tuple(defect for defect in self.defects if defect.blocking)

    @property
    def verdict_key(self) -> str:
        """Identify the open blocking defects, so the same verdict is recognised again."""
        identities = sorted(defect.identity for defect in self.blocking)
        return sha256(dumps(identities, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class ReviewerRun:
    """What validating one run of a review stage needs."""

    severities: RubricSeverities
    target: str
    # The open defects of the review that caused the last maker rerun, from the second review on.
    previous: tuple[Defect, ...] | None


def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidReviewError("The review file repeats a key.")
    return result


def parse_review(contents: bytes, severities: RubricSeverities) -> Review:
    """Read a review file against its schema and the rubric's severity table."""
    try:
        data = loads(contents.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (UnicodeDecodeError, JSONDecodeError) as error:
        raise InvalidReviewError(f"The review file is not UTF-8 JSON: {error}") from error
    mismatch = best_match(REVIEW_VALIDATOR.iter_errors(data))
    if mismatch is not None or not isinstance(data, dict):
        where = "/".join(str(part) for part in mismatch.absolute_path) if mismatch else ""
        detail = mismatch.message if mismatch else "expected an object"
        raise InvalidReviewError(f"The review file does not match its schema at /{where}: {detail}")
    defects = []
    for entry in data["defects"]:
        code = entry["code"]
        fixed = severities.severities.get(code)
        if fixed is None:
            raise InvalidReviewError(
                f"The review file uses a defect code the rubric does not define: {code!r}."
            )
        severity: Severity = entry.get("severity", fixed)
        if SEVERITY_RANK[severity] < SEVERITY_RANK[fixed]:
            raise InvalidReviewError(
                f"The review file lowers defect {code!r} to {severity}; the rubric fixes it at {fixed}."
            )
        defects.append(
            Defect(
                code,
                severity,
                entry["location"],
                entry["excerpt"],
                entry["suggestion"],
                entry["target"],
                entry.get("status", "open"),
            )
        )
    items = tuple(item["item"] for item in data.get("cannot_judge", []))
    return Review(tuple(defects), items)


def validate_review(
    review: Review, *, target: str, artifact_texts: Iterable[str], previous: tuple[Defect, ...] | None
) -> None:
    """Check what the schema cannot: targets, excerpts and the defects carried from the last round."""
    texts = [normalize_whitespace(text) for text in artifact_texts]
    seen: set[tuple[str, str, str]] = set()
    carried = {defect.identity for defect in previous or ()}
    for defect in review.defects:
        label = f"defect {defect.code!r} at {defect.location!r}"
        if defect.target != target:
            raise InvalidReviewError(
                f"The review file targets stage {defect.target!r} with {label}; use {target!r}."
            )
        if defect.identity in seen:
            raise InvalidReviewError(f"The review file repeats {label}.")
        seen.add(defect.identity)
        if defect.identity not in carried:
            if defect.status == "resolved":
                raise InvalidReviewError(
                    f"The review file resolves {label}, which no previous review raised."
                )
            if previous is not None and defect.severity != "blocker":
                raise InvalidReviewError(f"After the first review, new {label} must be a blocker.")
        if defect.status == "open" and not any(
            normalize_whitespace(defect.excerpt) in text for text in texts
        ):
            raise InvalidReviewError(f"The excerpt of {label} does not occur in the reviewed artifacts.")
    missing = carried - seen
    if missing:
        codes = ", ".join(sorted(repr(code) for code, _, _ in missing))
        raise InvalidReviewError(f"The review file must mark each previous defect open or resolved: {codes}.")


def decide_review(
    record: CrossReviewState, review: Review, severities: RubricSeverities, runs_per_round: int
) -> Literal["clear", "rerun"] | Escalation:
    """Decide what follows a review: the gate opens clear, the maker runs again, or the owner decides."""
    if any(item in severities.required for item in review.cannot_judge):
        return "cannot_judge"
    if not review.blocking:
        return "clear"
    if record.runs + runs_per_round > MAX_RUNS:
        return "run_cap"
    if review.verdict_key == record.triggered_by:
        return "no_progress"
    if record.rounds >= MAX_ROUNDS:
        return "round_cap"
    return "rerun"


def artifact_texts(paths: Iterable[Path]) -> list[str]:
    """Return the UTF-8 text of each file in the given artifacts, directories included."""
    texts = []
    for path in paths:
        files = sorted(item for item in path.rglob("*") if item.is_file()) if path.is_dir() else [path]
        for item in files:
            try:
                texts.append(item.read_bytes().decode("utf-8"))
            except UnicodeDecodeError:
                continue
    return texts


def defects_json(defects: Iterable[Defect]) -> str:
    return dumps([defect.as_json() for defect in defects], ensure_ascii=False, indent=2) + "\n"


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
