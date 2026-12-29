from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import file_digest, sha256
from json import dumps
from os import close, environ, fstat, read
from pathlib import Path
from stat import S_ISREG
from subprocess import DEVNULL, Popen, TimeoutExpired
from tempfile import TemporaryFile
from typing import Literal

from pydantic import ValidationError

from reel.artifacts import (
    ArtifactHashes,
    open_artifact_nofollow,
    require_no_symlink,
    verify_staged_artifacts,
)
from reel.channel import ReelError, StagePrerequisiteError
from reel.dependencies import prepare_dependencies
from reel.fingerprint import digest_payload
from reel.media_checks import MediaProbe, media_check_failure, probe_command
from reel.pipeline import (
    BuiltinCheck,
    ChannelSettings,
    CommandCheck,
    DeclaredCheck,
    Stage,
    StrictModel,
    declared_checks,
    load_pack,
    pack_checks,
)
from reel.stage_environment import IN_STAGE_ENV, interrupt_on_termination, stop_process_group
from reel.storage import write_atomically

CHECK_TIMEOUT = 120
MEDIA_CHECK_VERSION = 4


class CheckResult(StrictModel):
    artifact_hash: str
    definition_hash: str
    passed: bool


@dataclass(frozen=True)
class CheckOutcome:
    verdict: Literal["passed", "rejected", "error"]
    detail: str = ""


class BlockingCheckError(ReelError):
    def __init__(self, summary: str, details: list[str]) -> None:
        self.summary = summary
        super().__init__("\n".join(details))


def definition_hash(check: DeclaredCheck) -> str:
    check.validate_command()
    files = []
    for name, path in check.used_files():
        with path.open("rb") as stream:
            files.append((name, file_digest(stream, "sha256").hexdigest()))
    resolved_deps = check.resolved_dependencies()
    excluded = {"uses"}
    if isinstance(check.definition, CommandCheck) and not check.definition.dependencies:
        excluded.add("dependencies")
    definition = check.definition.model_dump(exclude=excluded)
    if resolved_deps:
        definition["dependencies"] = {
            name: list(dep.resolve_identity()) for name, dep in resolved_deps.items()
        }
    identity = [1, check.label, definition, files]
    if isinstance(check.definition, BuiltinCheck):
        identity.append(MEDIA_CHECK_VERSION)
    payload = dumps(identity, sort_keys=True).encode("utf-8")
    return sha256(payload).hexdigest()


def execute_check(check: DeclaredCheck, artifact: Path, lock_fd: int, *, root: Path) -> CheckOutcome:
    definition = check.definition
    dependency_paths = "{}"
    if isinstance(definition, BuiltinCheck):
        if not artifact.is_file():
            return CheckOutcome("rejected", "built-in media checks require a regular file")
        command = probe_command(artifact)
    else:
        try:
            resolved_deps = check.resolved_dependencies()
            if resolved_deps:
                prepared = prepare_dependencies(root, check.directory, resolved_deps)
                dependency_paths = dumps({name: str(path) for name, path in prepared.items()})
        except (ReelError, OSError) as error:
            if definition.blocking and isinstance(error, StagePrerequisiteError):
                raise
            return CheckOutcome("error", str(error))
        command = definition.command
    # A checker may start child processes. A file also avoids waiting for inherited pipes.
    with (
        TemporaryFile() as log,
        TemporaryFile() if isinstance(definition, BuiltinCheck) else nullcontext(log) as output_file,
    ):
        try:
            with (
                Popen(
                    command,
                    shell=False,
                    cwd=check.directory,
                    env={
                        **environ,
                        "REEL_DEPENDENCIES": dependency_paths,
                        IN_STAGE_ENV: "1",
                        "REEL_ARTIFACT": str(artifact),
                    },
                    stdin=DEVNULL,
                    stdout=output_file,
                    stderr=log,
                    pass_fds=(lock_fd,),
                    start_new_session=True,
                ) as process,
                interrupt_on_termination(),
            ):
                try:
                    status = process.wait(timeout=CHECK_TIMEOUT)
                except TimeoutExpired:
                    stop_process_group(process)
                    return CheckOutcome("error", f"timed out after {CHECK_TIMEOUT} seconds")
                except KeyboardInterrupt:
                    stop_process_group(process)
                    raise
                # A completed checker must not leave children writing into staging.
                stop_process_group(process)
        except OSError as error:
            return CheckOutcome("error", f"could not run command: {error.strerror or error}")

        if status == 0:
            if isinstance(definition, BuiltinCheck):
                output_file.seek(0)
                try:
                    probe = MediaProbe.model_validate_json(output_file.read())
                except ValidationError:
                    return CheckOutcome("error", "ffprobe returned invalid metadata")
                try:
                    detail = media_check_failure(definition.builtin, probe, artifact)
                except OSError as error:
                    return CheckOutcome("error", f"could not inspect media: {error.strerror or error}")
                if detail is not None:
                    return CheckOutcome("rejected", detail)
            return CheckOutcome("passed")
        end = log.seek(0, 2)
        log.seek(max(0, end - 1000))
        output = log.read(1000).decode("utf-8", errors="replace").strip()
        if isinstance(definition, BuiltinCheck):
            reason = f"ffprobe exited with status {status}"
        elif status == 1:
            return CheckOutcome("rejected", output)
        else:
            reason = f"command exited with status {status}"
        return CheckOutcome("error", f"{reason}: {output}" if output else reason)


def _check_message(label: str, artifact: str, *, rejected: bool) -> str:
    result = "did not pass" if rejected else "could not be completed"
    return f"Check {label} {result} for artifact {artifact!r}"


_DETAIL_UNAVAILABLE = "rejection detail unavailable"


def _detail_path(key: str, result: CheckResult) -> Path:
    identity = digest_payload([key, result.artifact_hash, result.definition_hash])
    return Path(".staging", "check-details", f"{identity}.txt")


def _save_detail(video: Path, key: str, result: CheckResult, detail: str) -> None:
    relative = _detail_path(key, result)
    target = video / relative
    try:
        require_no_symlink(video, relative)
        target.parent.mkdir(exist_ok=True)
        write_atomically(target, detail.encode("utf-8"))
    except (ReelError, OSError):
        # The diagnostic is local and optional; the check's verdict is not.
        pass


def _read_detail(video: Path, key: str, result: CheckResult) -> str | None:
    try:
        fd = open_artifact_nofollow(video, _detail_path(key, result))
        try:
            if S_ISREG(fstat(fd).st_mode):
                data = read(fd, 4097)
                if len(data) <= 4096:
                    return data.decode("utf-8")
        finally:
            close(fd)
    except (OSError, UnicodeError):
        pass
    return None


def recorded_check_details(
    video: Path, results: dict[str, CheckResult], failures: dict[str, set[str]]
) -> tuple[str, ...]:
    """Resolve only rejections named in the recorded failure summaries."""
    details = []
    for key, result in results.items():
        if result.passed:
            continue
        scope, _, check_key = key.rpartition(":")
        summaries = failures.get(scope)
        if not summaries:
            continue
        label, _, artifact = check_key.rpartition("/")
        summary = _check_message(label, artifact, rejected=True)
        if summary not in summaries:
            continue
        detail = _read_detail(video, key, result)
        if detail != "":
            prefix = f"{scope}: " if scope else ""
            details.append(f"{prefix}{summary}: {_DETAIL_UNAVAILABLE if detail is None else detail}")
    return tuple(details)


@dataclass(frozen=True)
class StageChecks:
    root: Path
    video: Path
    pack_dir: Path
    declarations: tuple[DeclaredCheck, ...]
    results: dict[str, CheckResult]
    blocking_only: bool = False
    scope: str = ""

    def prune(self, declarations: tuple[DeclaredCheck, ...] | None = None) -> None:
        current = self.declarations if declarations is None else declarations
        configured = {self.scope + check.key for check in current}
        if self.scope:
            affected = {key for key in self.results if key.startswith(self.scope)}
        else:
            affected = {key for key in self.results if ":" not in key.split("/", 1)[0]}
        for key in affected - configured:
            del self.results[key]

    def prune_items(self, stage_id: str, items: Iterable[str]) -> bool:
        """Drop the per-item results of retired items and of checks no longer declared."""
        active = {f"{stage_id}[{item}]" for item in items}
        configured = {check.key for check in self.declarations}
        stale = []
        for key in self.results:
            if not key.startswith(f"{stage_id}["):
                continue
            scope, separator, check_key = key.partition("]:")
            if f"{scope}]" not in active or not separator or check_key not in configured:
                stale.append(key)
        for key in stale:
            del self.results[key]
        return bool(stale)

    def current_declarations(self) -> tuple[DeclaredCheck, ...]:
        channel = ChannelSettings.read(self.root / "channel.yaml")
        pack = load_pack(self.pack_dir)
        return (*declared_checks(self.root, "channel", channel.checks), *pack_checks(self.pack_dir, pack))

    def run(
        self,
        stage: Stage,
        directory: Path,
        hashes: dict[str, ArtifactHashes],
        lock_fd: int,
        warn: Callable[[str], None],
    ) -> None:
        declarations = self.applicable_checks(self.declarations, stage)
        definitions = {key: snapshot(check) for key, check in declarations.items()}
        outcomes: dict[str, CheckOutcome] = {}
        verdicts: dict[str, CheckResult] = {}
        changed: set[str] = set()
        ran_command = False
        for key, check in declarations.items():
            if key in changed:
                continue
            digest, error = definitions[key]
            if digest is None:
                outcomes[key] = CheckOutcome("error", error)
                continue
            name = check.definition.artifact
            cached = self.results.get(key)
            artifact_hash = hashes[name].check
            if cached and (cached.artifact_hash, cached.definition_hash) == (artifact_hash, digest):
                if cached.passed:
                    outcomes[key] = CheckOutcome("passed")
                else:
                    saved = _read_detail(self.video, key, cached)
                    detail = "cached result"
                    if saved is None:
                        detail += f" ({_DETAIL_UNAVAILABLE})"
                    elif saved:
                        detail += f": {saved}"
                    outcomes[key] = CheckOutcome("rejected", detail)
                continue
            artifact = (directory / stage.produces[name].path).absolute()
            outcome = execute_check(check, artifact, lock_fd, root=self.root)
            verify_candidate(directory, stage, hashes)
            changed.update(self.check_for_definition_changes(stage, declarations, definitions, warn, changed))
            ran_command = True
            outcomes[key] = outcome
            if outcome.verdict != "error":
                verdicts[key] = CheckResult(
                    artifact_hash=artifact_hash, definition_hash=digest, passed=outcome.verdict == "passed"
                )

        if not ran_command:
            if declarations:
                verify_candidate(directory, stage, hashes)
            changed.update(self.check_for_definition_changes(stage, declarations, definitions, warn, changed))

        for key in changed:
            verdicts.pop(key, None)
            outcomes.pop(key, None)
        for key, result in verdicts.items():
            if not result.passed:
                _save_detail(self.video, key, result, outcomes[key].detail)
        self.results.update(verdicts)
        summaries = []
        details = []
        for key, outcome in outcomes.items():
            if outcome.verdict == "passed":
                continue
            check = declarations[key]
            summary = _check_message(
                check.label, check.definition.artifact, rejected=outcome.verdict == "rejected"
            )
            detail = f"{summary}: {outcome.detail}" if outcome.detail else summary
            if check.definition.blocking:
                summaries.append(summary)
                details.append(detail)
            else:
                warn(detail)
        if summaries:
            raise BlockingCheckError("; ".join(summaries), details)

    def verify_current_passes(self, stage: Stage, hashes: dict[str, ArtifactHashes]) -> None:
        for key, check in self.applicable_checks(self.current_declarations(), stage).items():
            result = self.results.get(key)
            digest, _ = snapshot(check)
            if (
                result is None
                or not result.passed
                or (result.artifact_hash, result.definition_hash)
                != (hashes[check.definition.artifact].check, digest)
            ):
                raise ReelError(f"Check {check.label} has no current passing result. Run reel approve again.")

    def check_for_definition_changes(
        self,
        stage: Stage,
        declarations: dict[str, DeclaredCheck],
        definitions: dict[str, tuple[str | None, str]],
        warn: Callable[[str], None],
        reported: set[str],
    ) -> set[str]:
        configured = self.current_declarations()
        self.prune(configured)
        current = self.applicable_checks(configured, stage)
        changed = set()
        for key in dict.fromkeys((*declarations, *current)):
            previous = declarations.get(key)
            latest = current.get(key)
            if previous and latest:
                before, after = definitions[key], snapshot(latest)
                if before == after and (before[0] is not None or previous.definition == latest.definition):
                    continue
            check = latest or declarations[key]
            message = f"Definition of check {check.label} changed during the stage."
            if (previous and previous.definition.blocking) or (latest and latest.definition.blocking):
                retry = "approve" if self.blocking_only else "tick"
                raise ReelError(f"{message} Run {retry} again.")
            if key not in reported:
                warn(
                    f"{message} Result discarded. "
                    "Check definitions will be evaluated when the stage runs again."
                )
                changed.add(key)
        return changed

    def applicable_checks(self, checks: tuple[DeclaredCheck, ...], stage: Stage) -> dict[str, DeclaredCheck]:
        return {
            self.scope + check.key: check
            for check in checks
            if check.definition.artifact in stage.produces
            and (check.definition.blocking or not self.blocking_only)
        }


def snapshot(check: DeclaredCheck) -> tuple[str | None, str]:
    try:
        return definition_hash(check), ""
    except (ReelError, OSError) as error:
        if check.definition.blocking and isinstance(error, StagePrerequisiteError):
            raise
        return None, str(error)


def verify_candidate(directory: Path, stage: Stage, expected: dict[str, ArtifactHashes]) -> None:
    try:
        verify_staged_artifacts(directory, stage.produces, expected)
    except (ReelError, OSError) as error:
        raise ReelError(f"Staged artifacts changed during checks: {error}") from error
