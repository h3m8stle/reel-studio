from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, flock
from hashlib import sha256
from json import dumps
from os import O_CREAT, O_NOFOLLOW, O_NONBLOCK, O_RDONLY, O_RDWR, close, environ, fdopen, fstat
from os import open as open_fd
from pathlib import Path
from shutil import copyfile
from stat import S_ISREG
from subprocess import DEVNULL, STDOUT, run
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Literal, Self, TextIO

from pydantic import Field, ValidationError

from reel.agents import (
    AGENT_ADAPTERS,
    AgentTimeoutError,
    InvalidBlockerError,
    RejectedOutput,
    ReviewedOutput,
    ReviewTask,
    agent_prompt,
    check_agent_blocked,
)
from reel.artifacts import (
    Promotion,
    discard_artifacts,
    inspect_artifacts,
    missing_artifacts,
    official_paths,
    require_no_symlink,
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
from reel.cross_review import (
    MAX_RUNS,
    Acceptance,
    CrossReviewState,
    CrossReviewSummary,
    Defect,
    DefectKey,
    Escalation,
    Review,
    ReviewerRun,
    artifact_texts,
    copy_reviewer_inputs,
    decide_review,
    defects_json,
    parse_review,
    summarize_cross_review,
    validate_review,
    with_effective_severities,
)
from reel.fingerprint import VideoParam, stage_fingerprint, stage_params
from reel.gates import (
    GateRejection,
    GateReview,
    GateState,
    ReviewRecord,
    check_reviewed_artifacts,
    inspect_gate,
    rejected_without_artifacts,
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
    REVIEW_FILENAME,
    AgentStage,
    ChannelSettings,
    Config,
    ResolvedPipeline,
    RubricSeverities,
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

REVIEW_DEFECTS_ENV = "REEL_REVIEW_DEFECTS"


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
        gate_exclusions: dict[str, set[str]] = {}
        for name, gate in self.gates.items():
            # Leave out unset fields so state written before them stays byte-identical.
            fields = {"rejection_pending"} if not gate.rejection_pending else set()
            if gate.cross_review is None:
                fields.add("cross_review")
            if fields:
                gate_exclusions[name] = fields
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
        reviewed=recorded_review(state, stage),
        run_capped=run_capped(state, stage, current=current),
    )


def run_capped(state: VideoState, stage: Stage, *, current: bool) -> bool:
    """Whether the run cap stopped a reviewed stage before it made current output.

    That covers a stage that never completed and one whose output is stale, so
    the owner can reject either and start a new cycle.
    """
    record = gate_record(state, stage) if stage.review is not None else None
    if record is None or record.escalation != "run_cap":
        return False
    return state.stages[stage.id].status != "complete" or not current


def recorded_review(state: VideoState, stage: Stage) -> ReviewRecord | None:
    """Return the review part of a reviewed stage's gate revision.

    It uses the hash recorded when the review file was promoted, so the review
    of an approved gate stays frozen while its review stage is stale.
    """
    if stage.review is None:
        return None
    gate = state.gates.get(stage.gate) if stage.gate is not None else None
    record = gate.cross_review if gate is not None else None
    file = next(iter(state.stages[stage.review].artifacts.values()), None)
    return ReviewRecord(file, record.accepted if record is not None else ())


def cross_review_record(state: VideoState, stage: Stage) -> CrossReviewState:
    if stage.gate is None:
        raise ReelError(f"Stage {stage.id!r} has no gate.")
    record = state.gates.setdefault(stage.gate, GateState())
    if record.cross_review is None:
        record.cross_review = CrossReviewState()
    return record.cross_review


def review_severities(pack_dir: Path, reviewer: AgentStage) -> RubricSeverities:
    if reviewer.rubric is None:
        raise ReelError(f"Review stage {reviewer.id!r} has no rubric.")
    path = resolve_used_file(pack_dir, f"Review stage {reviewer.id!r}", reviewer.rubric.severities)
    return RubricSeverities.read(path)


class ReviewChangedError(ReelError):
    """The promoted review file no longer has the hash recorded when it was promoted."""


def promoted_review_bytes(video: Path, state: VideoState, reviewer: Stage) -> bytes:
    """Read the promoted review file and check it is the one promoted.

    A gate's revision holds the hash recorded at promotion, so a verdict must be
    computed from exactly those bytes, read without following symbolic links.
    """
    expected = next(iter(state.stages[reviewer.id].artifacts.values()), None)
    if expected is None:
        raise ReelError(f"Review stage {reviewer.id!r} has not promoted a review.")
    relative = next(iter(official_paths(reviewer).values()))
    require_no_symlink(video, relative)
    fd = open_fd(video / relative, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    try:
        if not S_ISREG(fstat(fd).st_mode):
            raise ReelError(f"The review file must be a regular file: {relative}.")
    except BaseException:
        close(fd)
        raise
    with fdopen(fd, "rb") as stream:
        contents = stream.read()
    if sha256(contents).hexdigest() != expected:
        raise ReviewChangedError("The review file changed after it was promoted.")
    return contents


def review_file_changed(video: Path, state: VideoState, reviewer: Stage) -> bool:
    try:
        promoted_review_bytes(video, state, reviewer)
    except (ReelError, OSError):
        return True
    return False


def official_review(
    video: Path,
    pack_dir: Path,
    state: VideoState,
    reviewer: Stage,
    accepted: tuple[DefectKey, ...] = (),
    *,
    frozen: bool = False,
) -> tuple[Review, RubricSeverities]:
    """Read the promoted review file; defects the owner accepted no longer block.

    A frozen review is read without the current rubric's rules (ADR-0017).
    """
    if not isinstance(reviewer, AgentStage):
        raise ReelError(f"Review stage {reviewer.id!r} must be an agent stage.")
    severities = review_severities(pack_dir, reviewer)
    review = parse_review(promoted_review_bytes(video, state, reviewer), severities, frozen=frozen)
    return Review(review.defects, review.cannot_judge, accepted), severities


def gate_record(state: VideoState, stage: Stage) -> CrossReviewState | None:
    gate = state.gates.get(stage.gate) if stage.gate is not None else None
    return gate.cross_review if gate is not None else None


def review_stage_of(pipeline: ResolvedPipeline, maker: Stage) -> Stage:
    return next(stage for stage in pipeline.stages if stage.id == maker.review)


def runs_per_round(maker: Stage) -> int:
    # A round runs the maker, if it is an agent, and then its reviewer.
    return 2 if isinstance(maker, AgentStage) else 1


def review_settled(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, maker: Stage, *, reviewer_current: bool
) -> bool:
    """Whether the review lets the maker's gate open: clear, or escalated to the owner.

    Without a current review the gate opens only when the reviewer failed past its
    retries or could not run within the run cap.
    """
    record = gate_record(state, maker) or CrossReviewState()
    if not reviewer_current:
        return record.escalation in {"reviewer_failed", "run_cap"}
    if record.escalation is not None:
        return True
    reviewer = review_stage_of(pipeline, maker)
    review, severities = official_review(video, pipeline.pack_dir, state, reviewer, record.accepted)
    return decide_review(record, review, severities, runs_per_round(maker)) == "clear"


def gate_is_approved(video: Path, pipeline: ResolvedPipeline, state: VideoState, maker: Stage) -> bool:
    gate = state.gates.get(maker.gate) if maker.gate is not None else None
    if gate is None or gate.approved_revision is None:
        return False
    index = pipeline.stages.index(maker)
    review = stage_gate_review(video, pipeline, state, index)
    return review is not None and review.status == "approved"


def cross_review_summary(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    *,
    reviewer_current: bool,
    frozen: bool,
) -> CrossReviewSummary:
    """Summarise the review for status output; a review that cannot be read is reported, not fatal."""
    record = gate_record(state, maker)
    reviewer = review_stage_of(pipeline, maker)
    review = severities = None
    # A frozen review exists only if the review stage ever promoted one.
    readable = reviewer_current and (not frozen or bool(state.stages[reviewer.id].artifacts))
    try:
        if readable:
            accepted = record.accepted if record is not None else ()
            review, severities = official_review(
                video, pipeline.pack_dir, state, reviewer, accepted, frozen=frozen
            )
    except (ReelError, OSError) as error:
        summary = summarize_cross_review(record, None, None)
        return replace(summary, error=str(error))
    return summarize_cross_review(record, review, severities, frozen=frozen)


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
            maker = pipeline.stages[gate_index]
            frozen = gate_is_approved(video, pipeline, state, maker)
            if (
                not frozen
                and reports[stage.id].status == "complete"
                and review_file_changed(video, state, stage)
            ):
                reports[stage.id] = StageReport("stale", "The review file changed after it was promoted.")
            if frozen:
                # An approved gate freezes its review (ADR-0017); a review stage that
                # never promoted a review keeps its own status.
                if reports[stage.id].status != "complete" and progress.artifacts:
                    reports[stage.id] = StageReport(
                        "complete", f"Frozen while gate {maker.gate!r} is approved."
                    )
            else:
                review_clear = False
                try:
                    review_clear = review_settled(
                        video, pipeline, state, maker, reviewer_current=reports[stage.id].status == "complete"
                    )
                except (ReelError, OSError) as error:
                    reports[stage.id] = StageReport("blocked", str(error))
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
        if review is not None and gated.review is not None:
            summary = cross_review_summary(
                video,
                pipeline,
                state,
                gated,
                reviewer_current=reports[stage.id].status == "complete",
                frozen=review.status == "approved",
            )
            review = replace(review, cross_review=summary)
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
    root: Path,
    name: str,
    gate: str,
    revision: str,
    warn: Callable[[str], None],
    *,
    note: str | None = None,
    accept_reason: str | None = None,
) -> None:
    """Approve or reject the waiting gate; `accept_reason` approves its open review issues."""
    action = "approve" if note is None else "reject"
    require_outside_stage(f"Cannot {action} a gate")
    if note is not None:
        note = note.strip()
        if not note:
            raise ReelError("The rejection note must not be blank.")
    if accept_reason is not None:
        accept_reason = accept_reason.strip()
        if not accept_reason or note is not None:
            raise ReelError("Accepting defects needs a non-blank reason and applies only to approval.")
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
        if note is None and review.nothing_to_approve:
            raise ReelError(f"Gate {gate!r} has nothing to approve. {review.error}")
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
            # An owner action starts a new cross-review cycle (ADR-0017).
            if record.cross_review is not None:
                record.cross_review.reset_cycle()
            reset_review_attempts(state, stage, rerun=True)
            progress.status = "pending"
            progress.failures = 0
            progress.error = None
        else:
            acceptance = review_acceptance(video, pipeline, state, stage, status, gate, accept_reason)
            try:
                channel = ChannelSettings.read(root / "channel.yaml")
                declarations = (*declared_checks(root, "channel", channel.checks), *pipeline.checks)
                checks = StageChecks(
                    root, pipeline.pack_dir, declarations, state.check_results, blocking_only=True
                )
                hashes = check_reviewed_artifacts(
                    video,
                    stage,
                    record,
                    revision,
                    checks,
                    lock_fd,
                    warn,
                    reviewed=recorded_review(state, stage),
                )
                current_settings = VideoSettings.read(video / "video.yaml")
                current = video_pipeline(root, current_settings, state, validate_checks=False)
                if pipeline.pack_dir != current.pack_dir or pipeline.stages != current.stages:
                    raise ReelError("The pipeline changed during approval checks. Run reel gate show again.")
                current_status = inspect_pipeline(video, current, state, current_settings.params)
                current_review = next((item for item in current_status.gates if item.is_active), None)
                if current_review is None or current_review.id != gate or current_review.revision != revision:
                    raise ReelError("The review changed during approval checks. Run reel gate show again.")
                verify_review_unchanged(video, pipeline, state, stage)
            except (ReelError, OSError) as error:
                record.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
                record.error_revision = revision
                state.save(video)
                raise
            progress.artifacts = hashes
            record.approved_revision = revision
            record.error = None
            record.error_revision = None
            reset_review_attempts(state, stage, rerun=False)
            if record.cross_review is not None:
                record.cross_review.reset_cycle()
                if acceptance is not None:
                    # The accepted defects are part of the revision this approval holds.
                    record.cross_review.acceptances.append(acceptance)
                    approved, _ = inspect_gate(video, stage, record, recorded_review(state, stage))
                    acceptance.revision = record.approved_revision = approved or revision
        state.save(video)


def reset_review_attempts(state: VideoState, stage: Stage, *, rerun: bool) -> None:
    """Give a reviewed stage's review stage fresh attempts for the new gate cycle.

    After a rejection it runs again even if the maker makes the same output, so
    the new cycle can apply the owner's note. After an approval it keeps its
    status, frozen with the gate, but a later cycle starts with full retries.
    """
    if stage.review is None:
        return
    progress = state.stages[stage.review]
    progress.failures = 0
    progress.attempt_fingerprint = None
    if rerun:
        # Scheduled even if the maker's output does not change, so the owner's note
        # reaches a fresh review. The recorded review hash stays until it runs, so
        # the rejected revision can still be checked when the maker reruns.
        progress.status = "pending"
        progress.error = None


def verify_review_unchanged(video: Path, pipeline: ResolvedPipeline, state: VideoState, stage: Stage) -> None:
    """Refuse an approval whose review file changed while the approval checks ran.

    The verdict and any accepted defects were computed from bytes that matched
    the hash recorded at promotion, so the file must still match that hash.
    """
    if stage.review is None or not state.stages[stage.review].artifacts:
        return
    try:
        promoted_review_bytes(video, state, review_stage_of(pipeline, stage))
    except (ReelError, OSError) as error:
        raise ReelError("The review changed during approval checks. Run reel gate show again.") from error


def review_acceptance(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    stage: Stage,
    status: VideoStatus,
    gate: str,
    accept_reason: str | None,
) -> Acceptance | None:
    """Check that the approval matches the gate's review and return what it accepts.

    A gate whose review was escalated is approved only with --accept-defects, so
    open blocking defects or a failed reviewer are never waved through by accident.
    """
    record = gate_record(state, stage)
    escalation = record.escalation if record is not None else None
    if accept_reason is None:
        if escalation is not None:
            raise ReelError(
                f"Gate {gate!r} has open review issues: {escalation}. "
                'Approve with --accept-defects --reason "..." or reject with a note.'
            )
        return None
    if stage.review is None or record is None or escalation is None:
        raise ReelError(f"Gate {gate!r} has no review issues to accept. Approve without --accept-defects.")
    defects: list[DefectKey] = []
    if status.stages[stage.review].status == "complete":
        reviewer = review_stage_of(pipeline, stage)
        review, _ = official_review(video, pipeline.pack_dir, state, reviewer, record.accepted)
        keys = {(defect.key.code, defect.key.excerpt): defect.key for defect in review.blocking}
        defects = [keys[name] for name in sorted(keys)]
    return Acceptance(revision="", reason=accept_reason, escalation=escalation, defects=defects)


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


class RoundStarted:
    """A review sent defects back to the maker; the pipeline is walked again."""


ROUND_STARTED = RoundStarted()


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
    # Each round is bounded by the cross-review caps, so this loop ends.
    while True:
        outcome = run_pipeline_pass(
            root, video, pipeline, state, video_params, max_retries, lock_fd, checks, warn
        )
        if not isinstance(outcome, RoundStarted):
            return outcome


def reviewed_stage(pipeline: ResolvedPipeline, index: int) -> Stage | None:
    """Return the stage the review stage at `index` reviews; it runs just before it."""
    if index > 0 and pipeline.stages[index - 1].review == pipeline.stages[index].id:
        return pipeline.stages[index - 1]
    return None


def run_pipeline_pass(
    root: Path,
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    video_params: dict[str, VideoParam],
    max_retries: int,
    lock_fd: int,
    checks: StageChecks,
    warn: Callable[[str], None],
) -> str | None | RoundStarted:
    paths = stage_input_paths(video, pipeline)
    guarded = guarded_artifacts(pipeline)
    approved_gates: list[int] = []
    for index, stage in enumerate(pipeline.stages):
        progress = state.stages[stage.id]
        promotion = Promotion(video, stage.id)
        guard = ArtifactGuard(video, stage.id)
        inputs = stage_inputs(video, pipeline, stage, paths, video_params)
        current = progress.fingerprint == inputs.fingerprint
        # The maker and review stage of a cross-review share the maker's gate cycle.
        maker = reviewed_stage(pipeline, index)
        cycle_stage = maker if maker is not None else (stage if stage.review is not None else None)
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
        # A review file changed since its promotion no longer matches the gate's revision.
        review_changed = (
            maker is not None and progress.status == "complete" and review_file_changed(video, state, stage)
        )
        action: Literal["skip", "run", "exhausted", "capped"] = stage_action(
            progress, max_retries, stale=not current or bool(missing) or review_changed
        )
        frozen = maker is not None and gate_is_approved(video, pipeline, state, maker)
        if frozen:
            # An approved gate freezes its review: a changed rubric, agent or model
            # does not run the review stage again, and a failed one is not escalated
            # again after the owner accepted it (ADR-0017).
            action = "skip"
        if action == "exhausted":
            if progress.status == "running":
                progress.status = "failed"
                progress.error = "The previous attempt was interrupted."
                checks.prune()
                state.save(video)
            if maker is None:
                raise ReelError(f"Stage {stage.id!r} retries exhausted: {progress.error}")
            # A reviewer that keeps failing never passes; the owner decides at the gate.
            escalate(video, state, maker, "reviewer_failed")
        record = cross_review_record(state, cycle_stage) if cycle_stage is not None else None
        if (
            action == "run"
            and record is not None
            and isinstance(stage, AgentStage)
            and record.runs >= MAX_RUNS
        ):
            if maker is not None:
                escalate(video, state, maker, "run_cap")
                action = "capped"
            elif record.round_pending and current and not missing and progress.artifacts:
                # Failed maker runs promote nothing, so the official outputs are still
                # the ones last reviewed; the review stage reports the run cap.
                progress.status = "complete"
                progress.failures = 0
                progress.error = None
                progress.attempt_fingerprint = None
                record.round_pending = False
                state.save(video)
                action = "capped"
            else:
                # The cap covers the maker too (ADR-0017). Without reviewed output
                # the gate waits with nothing to approve until the owner rejects.
                escalate(video, state, stage, "run_cap")
                capped_review = stage_gate_review(video, pipeline, state, index, current=current)
                if capped_review is not None and capped_review.status == "waiting":
                    return capped_review.id
                raise ReelError(f"Stage {stage.id!r} reached the cap of {MAX_RUNS} agent runs.")
        if action == "run":
            defects: tuple[Defect, ...] = ()
            review_task = None
            if record is not None:
                defects, review_task = cross_review_inputs(video, pipeline, state, index, maker, record, warn)
                # Counted with the run's start, so an interrupted run still counts.
                if isinstance(stage, AgentStage):
                    record.runs += 1
                record.escalation = None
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
                    review_record=recorded_review(state, stage),
                    defects=defects,
                    review_task=review_task,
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
            if record is not None and maker is None:
                # The rerun a round asked for is done; the next maker run is not part of it.
                record.round_pending = False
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
        elif maker is not None:
            gate_index = index - 1
            # A frozen review of an approved gate can be stale; it is not acted on.
            reviewer_current = progress.status == "complete" and progress.fingerprint == inputs.fingerprint
            if reviewer_current and record is not None and start_round(video, pipeline, state, maker, record):
                return ROUND_STARTED
            settled = frozen or review_settled(
                video, pipeline, state, maker, reviewer_current=reviewer_current
            )
            review = stage_gate_review(video, pipeline, state, gate_index, review_clear=settled)
            if review is not None and review.status == "upcoming":
                # Never let later stages run past a gate whose review has not settled.
                raise ReelError(f"Gate {review.id!r} cannot open: its review has not settled.")
        if review is not None:
            if review.status in {"blocked", "missing"}:
                raise ReelError(f"Gate {review.id!r} is {review.status}. {review.error}")
            if review.status == "waiting":
                return review.id
            if review.status == "approved":
                approved_gates.append(gate_index)
    return None


def cross_review_inputs(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    index: int,
    maker: Stage | None,
    record: CrossReviewState,
    warn: Callable[[str], None],
) -> tuple[tuple[Defect, ...], ReviewerRun | None]:
    """Return the blocking defects a maker rerun must fix, or what its review stage needs.

    Both come from the official review that caused the last maker rerun, if any.
    A maker run that no round asked for starts a fresh review. A previous review
    the current rubric cannot read, because the rubric changed, is dropped: the
    next review starts afresh instead of failing every tick.
    """
    stage = pipeline.stages[index]
    reviewer = pipeline.stages[index + 1] if maker is None else stage
    if maker is None and not record.round_pending:
        record.triggered_by = None
    previous_review = None
    if record.triggered_by is not None:
        try:
            previous_review, _ = official_review(video, pipeline.pack_dir, state, reviewer, record.accepted)
        except (ReelError, OSError) as error:
            warn(
                f"The last review by stage {reviewer.id!r} cannot be read with the current rubric, "
                f"so the stage is reviewed afresh: {error}"
            )
            record.triggered_by = None
            record.round_pending = False
    if maker is None:
        return (previous_review.blocking if previous_review is not None else ()), None
    if not isinstance(stage, AgentStage):
        raise ReelError(f"Review stage {stage.id!r} must be an agent stage.")
    previous = previous_review.open_defects if previous_review is not None else None
    note = owner_note(state.gates.get(maker.gate) if maker.gate is not None else None)
    return (), ReviewerRun(review_severities(pipeline.pack_dir, stage), maker.id, previous, note)


def owner_note(gate: GateState | None) -> str | None:
    """Return the rejection note that started this gate cycle, if the owner rejected last."""
    if gate is None or gate.approved_revision is not None or gate.last_rejection is None:
        return None
    return gate.last_rejection.note


def escalate(video: Path, state: VideoState, maker: Stage, reason: Escalation | None) -> None:
    record = cross_review_record(state, maker)
    if record.escalation != reason:
        record.escalation = reason
        state.save(video)


def start_round(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, maker: Stage, record: CrossReviewState
) -> bool:
    """Act on a current review: send blocking defects back to the maker or settle the gate.

    The decision depends only on recorded state and the official review, and a
    round is recorded with the maker's reset in one save, so a tick interrupted
    on either side of that save neither skips nor repeats a round.
    """
    if gate_is_approved(video, pipeline, state, maker):
        return False
    review, severities = official_review(
        video, pipeline.pack_dir, state, review_stage_of(pipeline, maker), record.accepted
    )
    decision = decide_review(record, review, severities, runs_per_round(maker))
    if decision == "clear" and record.triggered_by is not None:
        # A settled review ends the run of rounds; the next review starts afresh.
        record.triggered_by = None
        record.escalation = None
        state.save(video)
    if decision != "rerun":
        escalate(video, state, maker, None if decision == "clear" else decision)
        return False
    record.rounds += 1
    record.triggered_by = review.verdict_key
    record.round_pending = True
    record.escalation = None
    progress = state.stages[maker.id]
    progress.status = "pending"
    progress.failures = 0
    progress.error = None
    state.save(video)
    return True


def log_tail(log: TextIO, extra: str = "") -> str:
    """Return the end of a stage log, with extra detail, as a suffix for an error message."""
    log.flush()
    log.seek(0)
    output = "\n".join(filter(None, (log.read().strip()[-1000:], extra)))
    return f": {output}" if output else ""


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
    review_record: ReviewRecord | None = None,
    defects: tuple[Defect, ...] = (),
    review_task: ReviewerRun | None = None,
) -> dict[str, str]:
    """Run a stage in staging and promote its outputs once they pass checks.

    `defects` are the blocking defects a review sends back to this stage, and
    `review_task` is set when the stage is a review stage.
    """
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
                reviewed = None
                previous_dir = scratch / "previous"
                previous_paths = {
                    name: previous_dir / artifact.path for name, artifact in stage.produces.items()
                }
                if gate is not None and gate.rejection_pending and gate.last_rejection is not None:
                    if rejected_without_artifacts(video, stage, gate, review_record):
                        # The run cap stopped this stage before it made anything to keep.
                        previous = RejectedOutput(gate.last_rejection.note, {})
                    else:
                        note = snapshot_rejected_artifacts(
                            video, stage, gate, previous_dir, review_record
                        ).note
                        previous = RejectedOutput(note, previous_paths)
                elif defects:
                    # Defects reach the maker as a rejection note does (ADR-0013).
                    snapshot_artifacts(promotion.destination, previous_dir, stage.produces)
                    reviewed = ReviewedOutput(defects_json(defects), previous_paths, owner_note(gate))
                artifact_paths, used_files = inputs.paths, inputs.used_files
                task = None
                if review_task is not None:
                    # A reviewer reads copies in its own scratch directory, never the maker's log.
                    copies = copy_reviewer_inputs(scratch, artifact_paths, used_files)
                    artifact_paths, used_files = copies.artifacts, copies.used_files
                    previous_defects = None
                    if review_task.previous is not None:
                        previous_defects = scratch / "previous-defects.json"
                        previous_defects.write_text(defects_json(review_task.previous), encoding="utf-8")
                    task = ReviewTask(review_task.target, previous_defects, review_task.owner_note)
                prompt = agent_prompt(
                    stage,
                    inputs.prompt,
                    identity,
                    artifact_paths,
                    inputs.params,
                    used_files=used_files,
                    previous=previous,
                    reviewed=reviewed,
                    review_task=task,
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
                except (ReelError, OSError) as error:
                    verify_official_artifacts(guard, snapshot, stage)
                    if isinstance(error, AgentTimeoutError):
                        # A timeout is a failed attempt like a crash; keep what the agent logged.
                        raise AgentTimeoutError(f"{error}{log_tail(log)}") from error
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
                env = {
                    **environ,
                    IN_STAGE_ENV: "1",
                    "REEL_BRIEF": str(video / "brief.md"),
                    "REEL_INPUTS": dumps({name: str(path) for name, path in inputs.paths.items()}),
                    "REEL_PARAMS": dumps(inputs.params, sort_keys=True, allow_nan=False),
                    "REEL_STAGING": str(work),
                }
                env.pop(REVIEW_DEFECTS_ENV, None)
                if defects:
                    # Commands do not read prompts, so defects arrive as a file (ADR-0017).
                    defects_file = scratch / "review-defects.json"
                    defects_file.write_text(defects_json(defects), encoding="utf-8")
                    env[REVIEW_DEFECTS_ENV] = str(defects_file)
                result = run(
                    stage.command,
                    cwd=pack_dir,
                    env=env,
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
                raise ReelError(f"{executor} exited with status {exit_code}{log_tail(log, blocker_error)}")

        candidate = scratch / "candidate"
        snapshot_artifacts(work, candidate, stage.produces)
        if review_task is not None:
            # Only a valid review file is promoted; the checks after it never count as a pass.
            review_path = candidate / REVIEW_FILENAME
            contents = review_path.read_bytes()
            review = parse_review(contents, review_task.severities)
            reviewed_texts = artifact_texts(path for name, path in inputs.paths.items() if name != "brief")
            validate_review(
                review,
                target=review_task.target,
                artifact_texts=reviewed_texts,
                previous=review_task.previous,
            )
            # Record each severity as judged now, so a later rubric edit cannot
            # change what an approved review showed (ADR-0017).
            review_path.write_bytes(with_effective_severities(contents, review))
        hashes = inspect_artifacts(candidate, stage.produces)

        checks.run(stage, candidate, hashes, lock_fd, warn)
        promotion.install(candidate)
        return {name: artifact.official for name, artifact in hashes.items()}
