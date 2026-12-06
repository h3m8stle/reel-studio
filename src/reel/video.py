from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, flock
from json import dumps
from os import O_CREAT, O_NOFOLLOW, O_NONBLOCK, O_RDONLY, O_RDWR, close, environ, fdopen, fstat
from os import open as open_fd
from pathlib import Path
from shutil import copyfile
from stat import S_ISREG
from subprocess import DEVNULL, STDOUT, run
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Literal, Self

from pydantic import Field, ValidationError

from reel.agents import AGENT_ADAPTERS, InvalidBlockerError, RejectedOutput, agent_prompt, check_agent_blocked
from reel.artifacts import (
    Promotion,
    discard_artifacts,
    inspect_artifacts,
    missing_artifacts,
    official_paths,
    snapshot_artifacts,
)
from reel.channel import (
    G1Revision,
    Name,
    ReelError,
    Sha256Hex,
    StagePrerequisiteError,
    channel_path,
    open_directory_nofollow,
    validate_name,
)
from reel.checks import BlockingCheckError, CheckResult, StageChecks
from reel.cross_review import copy_reviewer_inputs
from reel.fingerprint import VideoParam, stage_fingerprint, stage_params
from reel.gates import (
    GateRejection,
    GateReview,
    GateState,
    check_reviewed_artifacts,
    review_gate,
    snapshot_rejected_artifacts,
)
from reel.integrity import (
    ArtifactGuard,
    GuardedArtifact,
    GuardSnapshot,
    OfficialArtifactsChangedError,
    guarded_artifacts,
)
from reel.pipeline import (
    AgentStage,
    ChannelSettings,
    Config,
    ResolvedPipeline,
    Stage,
    StrictModel,
    declared_checks,
    is_review_stage,
    load_pipeline,
    resolve_used_file,
)
from reel.positioning import active_g1_revision, read_approved_positioning
from reel.stage_environment import IN_STAGE_ENV, require_outside_stage
from reel.storage import write_atomically

type StageStatus = Literal["pending", "running", "failed", "complete"]


class VideoSettings(Config):
    pipeline: str
    params: dict[Name, VideoParam] = Field(default_factory=dict)


class StageState(StrictModel):
    status: StageStatus = "pending"
    failures: int = Field(default=0, ge=0)
    error: str | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)
    fingerprint: Sha256Hex | None = None
    attempt_fingerprint: Sha256Hex | None = None


class VideoState(StrictModel):
    # Gate records are optional for videos created before pipeline gates.
    schema_version: Literal[1]
    g1_revision: G1Revision | None = None
    stages: dict[Name, StageState]
    check_results: dict[str, CheckResult] = Field(default_factory=dict)
    gates: dict[Name, GateState] = Field(default_factory=dict)

    @classmethod
    def load(cls, video: Path) -> Self:
        path = video / "state.json"
        try:
            return cls.model_validate_json(path.read_bytes())
        except ValidationError as error:
            raise ReelError(f"Invalid state in {path}: {error}") from error

    def save(self, video: Path) -> None:
        staging = video / ".staging"
        staging.mkdir(exist_ok=True)
        exclude = set()
        if self.g1_revision is None:
            exclude.add("g1_revision")
        if not self.check_results:
            exclude.add("check_results")
        if not self.gates:
            exclude.add("gates")
        gate_exclusions = {
            name: {"rejection_pending"} for name, gate in self.gates.items() if not gate.rejection_pending
        }
        contents = (
            self.model_dump_json(indent=2, exclude={"gates": gate_exclusions, **dict.fromkeys(exclude, True)})
            + "\n"
        )
        write_atomically(video / "state.json", contents.encode("utf-8"), staging=staging)


def stage_action(
    progress: StageState, max_retries: int, *, stale: bool = False
) -> Literal["skip", "run", "exhausted"]:
    if progress.status == "complete" and stale:
        return "run"
    if progress.status == "complete":
        return "skip"
    if progress.failures > max_retries:
        return "exhausted"
    return "run"


def video_path(root: Path, name: str) -> Path:
    validate_name(name, "video")
    return root / "videos" / name


@contextmanager
def shared_packs_lock(root: Path) -> Iterator[None]:
    packs_dir = root / "packs"
    if not packs_dir.exists() and not packs_dir.is_symlink():
        yield
        return
    if packs_dir.is_symlink():
        raise ReelError(f"Channel packs path must not be a symbolic link: {packs_dir}.")
    resolved_packs = channel_path(root.resolve(), packs_dir)
    lock_fd = open_directory_nofollow(resolved_packs, "Channel packs directory")
    try:
        flock(lock_fd, LOCK_SH)
        yield
    finally:
        flock(lock_fd, LOCK_UN)
        close(lock_fd)


def new_video(root: Path, name: str, pipeline: str, brief: Path) -> None:
    ChannelSettings.read(root / "channel.yaml")
    revision = active_g1_revision(root)
    with shared_packs_lock(root):
        resolved = load_pipeline(root, pipeline)
        video = video_path(root, name)
        if video.exists() or video.is_symlink():
            raise ReelError(f"Video {name!r} already exists.")
        video.parent.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=video.parent) as scratch:
            draft = Path(scratch) / name
            draft.mkdir()
            copyfile(brief, draft / "brief.md")
            (draft / "video.yaml").write_text(f"pipeline: {dumps(pipeline)}\n", encoding="utf-8")
            rules = ["/.staging/"]
            for stage in resolved.stages:
                if stage.produces_media:
                    for path in official_paths(stage).values():
                        literal = "".join(
                            "\\" + char if char in r"\*?[] " else char for char in path.as_posix()
                        )
                        rules.append(f"/{literal}")
            (draft / ".gitignore").write_text("\n".join(rules) + "\n", encoding="utf-8")
            VideoState(
                schema_version=1,
                g1_revision=revision,
                stages={stage.id: StageState() for stage in resolved.stages},
            ).save(draft)
            draft.rename(video)


def find_video(root: Path, name: str) -> Path:
    video = video_path(root, name)
    if video.is_symlink():
        raise ReelError(f"Video {name!r} must not use a symbolic link.")
    if not video.is_dir():
        raise ReelError(f"Unknown video {name!r}.")
    return video


def video_pipeline(
    root: Path, settings: VideoSettings, state: VideoState, *, validate_checks: bool
) -> ResolvedPipeline:
    pipeline = load_pipeline(root, settings.pipeline, validate_checks=validate_checks)
    if set(state.stages) != {stage.id for stage in pipeline.stages}:
        raise ReelError("The pipeline's stages do not match this video's recorded state.")
    return pipeline


def video_uses_pack(video_dir: Path, pack: str) -> bool:
    settings_path = video_dir / "video.yaml"
    try:
        fd = open_fd(settings_path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        try:
            if not S_ISREG(fstat(fd).st_mode):
                return True
        except BaseException:
            close(fd)
            raise
        with fdopen(fd, "rb") as stream:
            contents = stream.read()
        settings = VideoSettings.parse(contents, settings_path)
    except (OSError, ReelError):
        return True
    return settings.pipeline.startswith(f"{pack}.")


@contextmanager
def hold_pack_video_locks(root: Path, pack: str) -> Iterator[None]:
    videos_dir = channel_path(root, root / "videos")
    if not videos_dir.is_dir():
        yield
        return
    locked_fds: list[int] = []
    try:
        for entry in sorted(videos_dir.iterdir()):
            if not entry.is_dir():
                continue
            video_dir = channel_path(root, entry)
            if not video_uses_pack(video_dir, pack):
                continue
            staging = video_dir / ".staging"
            if staging.is_symlink():
                raise ReelError("Video staging must not use a symbolic link.")
            staging = channel_path(root, staging)
            staging.mkdir(exist_ok=True)
            lock_path = staging / "tick.lock"
            fd = open_fd(lock_path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
            try:
                if not S_ISREG(fstat(fd).st_mode):
                    raise ReelError(f"Video lock must be a regular file: {lock_path}.")
                flock(fd, LOCK_EX | LOCK_NB)
            except BlockingIOError as error:
                close(fd)
                raise ReelError(
                    f"Cannot update pack {pack!r} while video {entry.name!r} is running."
                ) from error
            except BaseException:
                close(fd)
                raise
            locked_fds.append(fd)
        yield
    finally:
        for fd in reversed(locked_fds):
            try:
                flock(fd, LOCK_UN)
            finally:
                close(fd)


def stage_gate_review(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    index: int,
    *,
    reachable: bool = True,
    current: bool = True,
    review_clear: bool = True,
) -> GateReview | None:
    """Review the gate of the stage at `index`.

    `review_clear` is False while the stage's review stage has not cleared its
    output; the gate then stays upcoming unless it was already approved.
    """
    stage = pipeline.stages[index]
    if stage.gate is None:
        return None
    downstream_started = any(
        state.stages[later.id].status != "pending"
        for later in pipeline.stages[index + 1 :]
        if later.id != stage.review
    )
    return review_gate(
        video,
        stage,
        state.gates.get(stage.gate, GateState()),
        complete=state.stages[stage.id].status == "complete" and review_clear,
        reachable=reachable,
        downstream_started=downstream_started,
        current=current,
    )


@dataclass(frozen=True)
class StageReport:
    status: StageStatus | Literal["stale", "waiting", "missing", "blocked"]
    detail: str | None = None


@dataclass(frozen=True)
class VideoStatus:
    stages: dict[str, StageReport]
    gates: tuple[GateReview, ...] = ()
    error: str | None = None


def stage_input_paths(video: Path, pipeline: ResolvedPipeline) -> dict[str, Path]:
    paths = {"brief": video / "brief.md"}
    for stage in pipeline.stages:
        paths.update({name: video / path for name, path in official_paths(stage).items()})
    return paths


@dataclass(frozen=True)
class StageInputs:
    paths: dict[str, Path]
    params: dict[str, VideoParam]
    fingerprint: str
    used_files: dict[str, Path]
    prompt: str


def stage_inputs(
    video: Path,
    pipeline: ResolvedPipeline,
    stage: Stage,
    paths: dict[str, Path],
    video_params: dict[str, VideoParam],
) -> StageInputs:
    names = stage.needs
    if is_review_stage(stage) and "brief" not in names:
        # A reviewer always reads the brief, so the brief is part of its fingerprint.
        names = ["brief", *names]
    selected = {name: paths[name] for name in names}
    missing = missing_artifacts(video, (path.relative_to(video) for path in selected.values()))
    if missing:
        raise ReelError(f"Missing inputs for stage {stage.id!r}: {', '.join(map(str, missing))}.")
    params = stage_params(stage, video_params)
    prompt = pipeline.agent_prompts.get(stage.id, "")
    used_files = {
        name: resolve_used_file(pipeline.pack_dir, f"Stage {stage.id!r}", name) for name in stage.uses
    }
    fingerprint = stage_fingerprint(stage, selected, params, used_files, prompt)
    return StageInputs(selected, params, fingerprint, used_files, prompt)


def recorded_reports(state: VideoState) -> dict[str, StageReport]:
    return {stage: StageReport(progress.status, progress.error) for stage, progress in state.stages.items()}


def missing_artifact_detail(video: Path, stage: Stage) -> str | None:
    missing = missing_artifacts(video, official_paths(stage).values())
    return f"Missing artifacts: {', '.join(map(str, missing))}." if missing else None


def completed_stage_report(video: Path, stage: Stage, progress: StageState, *, current: bool) -> StageReport:
    detail = missing_artifact_detail(video, stage)
    if not current:
        if progress.fingerprint is None:
            detail = f"No recorded fingerprint. {detail}" if detail else "No recorded fingerprint."
        return StageReport("stale", detail)
    if detail:
        return StageReport("missing", detail)
    return StageReport(progress.status, progress.error)


def inspect_pipeline(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, video_params: dict[str, VideoParam]
) -> VideoStatus:
    reports = recorded_reports(state)
    gates = []
    paths = stage_input_paths(video, pipeline)
    unavailable: dict[str, bool] = {}
    # Review stage id -> index and currency of the stage whose gate waits for it.
    held_gates: dict[str, tuple[int, bool]] = {}
    reachable = True
    for index, stage in enumerate(pipeline.stages):
        progress = state.stages[stage.id]
        current = True
        waiting_on = sorted(set(stage.needs).intersection(unavailable))
        if waiting_on:
            current = not any(unavailable[name] for name in waiting_on)
            if progress.status == "complete":
                reports[stage.id] = StageReport("waiting", f"Inputs pending: {', '.join(waiting_on)}.")
        elif progress.status == "complete" or progress.fingerprint is not None:
            current = False
            try:
                inputs = stage_inputs(video, pipeline, stage, paths, video_params)
                current = progress.fingerprint == inputs.fingerprint
                if progress.status == "complete":
                    reports[stage.id] = completed_stage_report(video, stage, progress, current=current)
            except (ReelError, OSError) as error:
                if progress.status == "complete":
                    reports[stage.id] = StageReport("blocked", str(error))

        report = reports[stage.id]
        if (
            stage.produces_media
            and progress.artifacts
            and report.status in {"waiting", "running", "failed", "pending"}
        ):
            try:
                missing_detail = missing_artifact_detail(video, stage)
                if missing_detail:
                    detail = f"{report.detail} {missing_detail}" if report.detail else missing_detail
                    reports[stage.id] = StageReport(report.status, detail)
            except (ReelError, OSError) as error:
                reports[stage.id] = StageReport("blocked", str(error))

        if stage.review is not None:
            # The gate opens after the review stage, which runs next (ADR-0017).
            held_gates[stage.review] = (index, current)
            if reports[stage.id].status != "complete" or not current:
                unavailable.update(
                    dict.fromkeys(stage.produces, awaiting_revision(reports[stage.id], current, None))
                )
            continue
        gate_index, gate_current, review_clear = index, current, True
        if stage.id in held_gates:
            gate_index, gate_current = held_gates.pop(stage.id)
            review_clear = reports[stage.id].status == "complete"
        gated = pipeline.stages[gate_index]
        review = stage_gate_review(
            video,
            pipeline,
            state,
            gate_index,
            reachable=reachable,
            current=gate_current,
            review_clear=review_clear,
        )
        if review is not None:
            gates.append(review)
        ready = reports[gated.id].status == "complete" and (review is None or review.status == "approved")
        reachable = reachable and ready
        if not ready:
            awaiting = awaiting_revision(reports[gated.id], gate_current, review)
            unavailable.update(dict.fromkeys(gated.produces, awaiting))
    return VideoStatus(reports, tuple(gates))


def awaiting_revision(report: StageReport, current: bool, review: GateReview | None) -> bool:
    # A later gate can show an existing approval while blocked upstream,
    # but it cannot show it as current if the upstream revision may change.
    return (
        not current
        or report.status in {"pending", "running", "failed", "missing"}
        or (review is not None and review.status == "waiting")
    )


def video_status(root: Path, name: str) -> VideoStatus:
    video = find_video(root, name)
    state = VideoState.load(video)
    try:
        with shared_packs_lock(root):
            settings = VideoSettings.read(video / "video.yaml")
            pipeline = video_pipeline(root, settings, state, validate_checks=False)
            return inspect_pipeline(video, pipeline, state, settings.params)
    except (ReelError, OSError) as error:
        return VideoStatus(recorded_reports(state), error=str(error))


def show_gate(root: Path, name: str, gate: str | None) -> GateReview:
    status = video_status(root, name)
    if status.error:
        raise ReelError(status.error)
    reviews = status.gates
    for review in reviews:
        if review.id == gate or (gate is None and review.is_active):
            return review
    if gate is None:
        raise ReelError(f"Video {name!r} has no gate waiting for review.")
    raise ReelError(f"Unknown gate {gate!r} for video {name!r}.")


@contextmanager
def lock_video(video: Path) -> Iterator[int]:
    staging = video / ".staging"
    lock_path = staging / "tick.lock"
    if staging.is_symlink() or lock_path.is_symlink():
        raise ReelError("Video staging and its lock must not use a symbolic link.")
    staging.mkdir(exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError as error:
            raise ReelError(f"Video {video.name!r} is already running.") from error
        interrupted = False
        try:
            yield lock.fileno()
        except KeyboardInterrupt:
            interrupted = True
            raise
        finally:
            # An interrupted command can still be using staging with the inherited lock.
            if not interrupted:
                flock(lock, LOCK_UN)


def tick_video(root: Path, name: str, warn: Callable[[str], None]) -> str | None:
    video = find_video(root, name)
    with lock_video(video) as lock_fd:
        state = VideoState.load(video)
        recover_promotions(video, state)
        recover_agent_guards(video, state)
        settings = ChannelSettings.read(root / "channel.yaml")
        video_settings = VideoSettings.read(video / "video.yaml")
        pipeline = video_pipeline(root, video_settings, state, validate_checks=True)
        channel_checks = declared_checks(root, "channel", settings.checks)
        for check in channel_checks:
            check.validate()
        checks = StageChecks(
            root, pipeline.pack_dir, (*channel_checks, *pipeline.checks), state.check_results
        )
        declared_gates = {stage.gate for stage in pipeline.stages}
        retired_rejections = [
            gate
            for name, gate in state.gates.items()
            if gate.rejection_pending and name not in declared_gates
        ]
        if retired_rejections:
            for gate in retired_rejections:
                gate.rejection_pending = False
            state.save(video)
        return run_pipeline(
            root, video, pipeline, state, video_settings.params, settings.max_retries, lock_fd, checks, warn
        )


def decide_gate(
    root: Path, name: str, gate: str, revision: str, warn: Callable[[str], None], *, note: str | None = None
) -> None:
    action = "approve" if note is None else "reject"
    require_outside_stage(f"Cannot {action} a gate")
    if note is not None:
        note = note.strip()
        if not note:
            raise ReelError("The rejection note must not be blank.")
    video = find_video(root, name)
    with lock_video(video) as lock_fd:
        state = VideoState.load(video)
        recover_promotions(video, state)
        recover_agent_guards(video, state)
        # Approval validates the blocking checks for the artifacts at this gate.
        # The check command validates declarations across the channel and all installed packs.
        video_settings = VideoSettings.read(video / "video.yaml")
        pipeline = video_pipeline(root, video_settings, state, validate_checks=False)
        status = inspect_pipeline(video, pipeline, state, video_settings.params)
        review = next((item for item in status.gates if item.is_active), None)
        if review is None or review.id != gate:
            raise ReelError(f"Gate {gate!r} is not the gate waiting for review. Run reel gate show.")
        if review.status != "waiting":
            raise ReelError(f"Gate {gate!r} is {review.status}. {review.error}")
        if revision != review.revision:
            raise ReelError(f"Gate {gate!r} does not match the requested revision. Run reel gate show again.")

        stage = next(stage for stage in pipeline.stages if stage.id == review.stage)
        record = state.gates.setdefault(gate, GateState())
        progress = state.stages[stage.id]
        if note is not None:
            record.last_rejection = GateRejection(revision=revision, note=note)
            record.rejection_pending = True
            record.review_round += 1
            record.approved_revision = None
            record.error = None
            record.error_revision = None
            progress.status = "pending"
            progress.failures = 0
            progress.error = None
        else:
            try:
                channel = ChannelSettings.read(root / "channel.yaml")
                declarations = (*declared_checks(root, "channel", channel.checks), *pipeline.checks)
                checks = StageChecks(
                    root, pipeline.pack_dir, declarations, state.check_results, blocking_only=True
                )
                hashes = check_reviewed_artifacts(video, stage, record, revision, checks, lock_fd, warn)
                current_settings = VideoSettings.read(video / "video.yaml")
                current = video_pipeline(root, current_settings, state, validate_checks=False)
                if pipeline.pack_dir != current.pack_dir or pipeline.stages != current.stages:
                    raise ReelError("The pipeline changed during approval checks. Run reel gate show again.")
                current_status = inspect_pipeline(video, current, state, current_settings.params)
                current_review = next((item for item in current_status.gates if item.is_active), None)
                if current_review is None or current_review.id != gate or current_review.revision != revision:
                    raise ReelError("The review changed during approval checks. Run reel gate show again.")
            except (ReelError, OSError) as error:
                record.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
                record.error_revision = revision
                state.save(video)
                raise
            progress.artifacts = hashes
            record.approved_revision = revision
            record.error = None
            record.error_revision = None
        state.save(video)


def rerun_changed_media(state: VideoState, changed: tuple[GuardedArtifact, ...], agent_stage_id: str) -> None:
    for artifact in changed:
        if artifact.media and artifact.stage in state.stages:
            progress = state.stages[artifact.stage]
            if progress.status == "complete":
                progress.status = "pending"
                progress.error = f"Stage {agent_stage_id!r} changed {artifact.path}; it runs again."


def recover_agent_guards(video: Path, state: VideoState) -> None:
    for stage_id in state.stages:
        guard = ArtifactGuard(video, stage_id)
        changed = guard.recover()
        if changed:
            rerun_changed_media(state, changed, stage_id)
            state.save(video)
        # Discard only after state records the media to make again.
        guard.discard()


def verify_official_artifacts(guard: ArtifactGuard, snapshot: GuardSnapshot, stage: AgentStage) -> None:
    result = guard.verify_and_restore(snapshot)
    if result.changed or result.journal_altered:
        # Keep the journal until run_pipeline has recorded the failure.
        raise OfficialArtifactsChangedError(stage.agent, result)
    guard.discard()


def recover_promotions(video: Path, state: VideoState) -> None:
    for stage_id, progress in state.stages.items():
        promotion = Promotion(video, stage_id)
        if promotion.journal.exists():
            promotion.recover(committed=progress.status == "complete")
        elif progress.status == "running" and not progress.artifacts and promotion.destination.exists():
            # Older versions could install a first output before recording completion.
            if promotion.destination.parent.is_symlink() or promotion.destination.is_symlink():
                raise ReelError(f"Official directory for stage {stage_id!r} must not use a symbolic link.")
            discard_artifacts(promotion.destination)


def run_pipeline(
    root: Path,
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    video_params: dict[str, VideoParam],
    max_retries: int,
    lock_fd: int,
    checks: StageChecks,
    warn: Callable[[str], None],
) -> str | None:
    paths = stage_input_paths(video, pipeline)
    guarded = guarded_artifacts(pipeline)
    approved_gates: list[int] = []
    for index, stage in enumerate(pipeline.stages):
        progress = state.stages[stage.id]
        promotion = Promotion(video, stage.id)
        guard = ArtifactGuard(video, stage.id)
        inputs = stage_inputs(video, pipeline, stage, paths, video_params)
        current = progress.fingerprint == inputs.fingerprint
        # A reviewed stage's gate can only be approved or blocked here; it opens after its review.
        review_clear = stage.review is None
        review = stage_gate_review(video, pipeline, state, index, current=current, review_clear=review_clear)
        if review is not None:
            if review.status == "blocked":
                raise ReelError(f"Gate {review.id!r} is blocked. {review.error}")
            if review.status == "missing" and not stage.produces_media:
                progress.status = "pending"
                progress.failures = 0
            if review.status == "approved" and progress.status != "complete":
                # The approved output was restored after a failed repair.
                hashes = inspect_artifacts(promotion.destination, stage.produces)
                progress.status = "complete"
                progress.failures = 0
                progress.error = None
                progress.attempt_fingerprint = None
                progress.artifacts = {name: artifact.official for name, artifact in hashes.items()}
                state.save(video)
        missing = progress.status == "complete" and missing_artifacts(video, official_paths(stage).values())
        if progress.attempt_fingerprint not in (None, inputs.fingerprint):
            progress.failures = 0
        action = stage_action(progress, max_retries, stale=not current or bool(missing))
        if action == "exhausted":
            if progress.status == "running":
                progress.status = "failed"
                progress.error = "The previous attempt was interrupted."
                checks.prune()
                state.save(video)
            raise ReelError(f"Stage {stage.id!r} retries exhausted: {progress.error}")
        if action == "run":
            if progress.status == "complete":
                progress.failures = 0
            progress.status = "running"
            progress.error = None
            progress.attempt_fingerprint = inputs.fingerprint
            checks.prune()
            state.save(video)
            gate = state.gates.get(stage.gate) if stage.gate is not None else None
            try:
                progress.artifacts = run_stage(
                    root,
                    pipeline.pack_dir,
                    stage,
                    promotion,
                    inputs,
                    guard=guard,
                    guarded=guarded,
                    g1_revision=state.g1_revision,
                    gate=gate,
                    lock_fd=lock_fd,
                    checks=checks,
                    warn=warn,
                )
            except (ReelError, OSError) as error:
                promotion.recover(committed=False)
                progress.status = "failed"
                if not isinstance(error, StagePrerequisiteError):
                    progress.failures += 1
                progress.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
                if isinstance(error, OfficialArtifactsChangedError):
                    rerun_changed_media(state, error.changed, stage.id)
                    state.save(video)
                    # Discard only after state records the failure and the media to make again.
                    guard.discard()
                else:
                    state.save(video)
                limit = " — retries exhausted" if stage_action(progress, max_retries) == "exhausted" else ""
                raise ReelError(f"Stage {stage.id!r} failed{limit}: {error}") from error
            progress.status = "complete"
            progress.failures = 0
            progress.fingerprint = inputs.fingerprint
            progress.attempt_fingerprint = None
            if gate is not None:
                gate.rejection_pending = False
            state.save(video)
            try:
                promotion.recover(committed=True)
            except OSError as error:
                warn(f"Could not clean up promotion for stage {stage.id!r}: {error}")
            # An executor can change an earlier official input while this tick holds the lock.
            # Check those approvals again before another stage can consume the changed input.
            for earlier in approved_gates:
                previous = stage_gate_review(video, pipeline, state, earlier)
                if previous is not None and previous.status != "approved":
                    raise ReelError(
                        f"Gate {previous.id!r} changed during the tick. {previous.error or ''}".strip()
                    )
            review = stage_gate_review(video, pipeline, state, index, review_clear=review_clear)
        gate_index = index
        if stage.review is not None:
            # Decided after its review stage, which comes next.
            review = None
        elif index > 0 and pipeline.stages[index - 1].review == stage.id:
            # This review stage is complete and current, so its stage's gate can open.
            gate_index = index - 1
            review = stage_gate_review(video, pipeline, state, gate_index)
        if review is not None:
            if review.status in {"blocked", "missing"}:
                raise ReelError(f"Gate {review.id!r} is {review.status}. {review.error}")
            if review.status == "waiting":
                return review.id
            if review.status == "approved":
                approved_gates.append(gate_index)
    return None


def run_stage(
    root: Path,
    pack_dir: Path,
    stage: Stage,
    promotion: Promotion,
    inputs: StageInputs,
    *,
    guard: ArtifactGuard,
    guarded: tuple[GuardedArtifact, ...],
    g1_revision: G1Revision | None,
    gate: GateState | None,
    lock_fd: int,
    checks: StageChecks,
    warn: Callable[[str], None],
) -> dict[str, str]:
    video = promotion.video
    with TemporaryDirectory(prefix=f"{stage.id}-", dir=video / ".staging") as directory:
        scratch = Path(directory)
        work = scratch / "work"
        work.mkdir()
        # A background process can inherit stdout after the stage command exits.
        # Log to a file so checking the result does not wait for it to close a pipe.
        with TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
            blocker_error = ""
            if isinstance(stage, AgentStage):
                if g1_revision is None:
                    raise StagePrerequisiteError(
                        "This video has no pinned G1 revision. Start a video with an approved G1."
                    )
                try:
                    identity = read_approved_positioning(root, g1_revision)
                except (ReelError, OSError) as error:
                    raise StagePrerequisiteError(str(error)) from error
                previous = None
                if gate is not None and gate.rejection_pending:
                    previous_dir = scratch / "previous"
                    note = snapshot_rejected_artifacts(video, stage, gate, previous_dir).note
                    previous = RejectedOutput(
                        note,
                        {name: previous_dir / artifact.path for name, artifact in stage.produces.items()},
                    )
                artifact_paths, used_files = inputs.paths, inputs.used_files
                if stage.rubric is not None:
                    # A reviewer reads copies in its own scratch directory, never the maker's log.
                    copies = copy_reviewer_inputs(scratch, artifact_paths, used_files)
                    artifact_paths, used_files = copies.artifacts, copies.used_files
                prompt = agent_prompt(
                    stage,
                    inputs.prompt,
                    identity,
                    artifact_paths,
                    inputs.params,
                    used_files=used_files,
                    previous=previous,
                )
                adapter = AGENT_ADAPTERS[stage.agent]
                # The prompt names official artifacts by absolute path and Codex runs
                # without a sandbox, so verify them afterwards instead of trusting the
                # prompt. Command stages are pack code trusted like the harness
                # (ADR-0002), and hashing every artifact, media included, before each
                # render would slow Long videos, so only agent stages are guarded.
                snapshot = guard.capture(guarded)
                try:
                    exit_code = adapter.run(stage.model, prompt, work, log, lock_fd)
                except (ReelError, OSError):
                    verify_official_artifacts(guard, snapshot, stage)
                    raise
                verify_official_artifacts(guard, snapshot, stage)
                try:
                    check_agent_blocked(work)
                except InvalidBlockerError as error:
                    if not exit_code:
                        raise
                    blocker_error = str(error)
                executor = f"Agent {stage.agent!r}"
            else:
                result = run(
                    stage.command,
                    cwd=pack_dir,
                    env={
                        **environ,
                        IN_STAGE_ENV: "1",
                        "REEL_BRIEF": str(video / "brief.md"),
                        "REEL_INPUTS": dumps({name: str(path) for name, path in inputs.paths.items()}),
                        "REEL_PARAMS": dumps(inputs.params, sort_keys=True, allow_nan=False),
                        "REEL_STAGING": str(work),
                    },
                    stdin=DEVNULL,
                    stdout=log,
                    stderr=STDOUT,
                    # Keep the video locked if the CLI exits while this command is still running.
                    pass_fds=(lock_fd,),
                    check=False,
                    shell=False,
                )
                exit_code = result.returncode
                executor = "Command"
            if exit_code:
                log.seek(0)
                output = log.read().strip()[-1000:]
                if blocker_error:
                    output = "\n".join(filter(None, (output, blocker_error)))
                detail = f": {output}" if output else ""
                raise ReelError(f"{executor} exited with status {exit_code}{detail}")

        candidate = scratch / "candidate"
        snapshot_artifacts(work, candidate, stage.produces)
        hashes = inspect_artifacts(candidate, stage.produces)

        checks.run(stage, candidate, hashes, lock_fd, warn)
        promotion.install(candidate)
        return {name: artifact.official for name, artifact in hashes.items()}
