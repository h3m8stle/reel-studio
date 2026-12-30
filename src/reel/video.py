from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, flock
from functools import partial
from hashlib import sha256
from itertools import islice
from json import dumps
from os import O_CREAT, O_NOFOLLOW, O_NONBLOCK, O_RDONLY, O_RDWR, close, environ, fdopen, fstat, pread
from os import open as open_fd
from pathlib import Path
from shutil import copyfile, which
from stat import S_ISREG
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
from time import monotonic, sleep
from typing import Literal, Self, TextIO
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, ValidationError

from reel.agents import (
    AGENT_ADAPTERS,
    AgentTimeoutError,
    InvalidBlockerError,
    RejectedOutput,
    ReviewedOutput,
    ReviewTask,
    agent_preflight_warning,
    agent_prompt,
    check_agent_blocked,
)
from reel.artifacts import (
    ArtifactHashes,
    Promotion,
    artifact_hashes,
    discard_artifacts,
    inspect_artifacts,
    missing_artifacts,
    official_paths,
    promoted_hashes,
    require_no_symlink,
    snapshot_artifacts,
)
from reel.channel import (
    NAME_ADAPTER,
    G1Revision,
    Name,
    ReelError,
    Sha256Hex,
    StagePrerequisiteError,
    channel_path,
    independent_file,
    open_directory_nofollow,
    validate_name,
)
from reel.checks import BlockingCheckError, CheckResult, StageChecks
from reel.cross_review import (
    MAX_REVIEWS,
    MAX_RUNS,
    Acceptance,
    AcceptedDefectKey,
    CrossReviewState,
    CrossReviewSummary,
    Defect,
    Escalation,
    PreviousVideoReview,
    Review,
    ReviewCounts,
    ReviewerRun,
    UnmappedDefect,
    VideoReviewOrigin,
    artifact_texts,
    copy_reviewer_inputs,
    decide_review,
    defects_json,
    freeze_review,
    normalize_whitespace,
    parse_review,
    summarize_cross_review,
    text_anchor_matches,
    validate_review,
    validate_video_target,
)
from reel.dependencies import prepare_dependencies
from reel.fingerprint import VideoParam, digest_payload, stage_fingerprint, stage_params
from reel.foreach import Collection, Item, Member, read_items
from reel.gates import (
    GateRejection,
    GateReview,
    GateState,
    ReviewRecord,
    approval_output_digest,
    check_reviewed_artifacts,
    collection_revision,
    empty_revision,
    foreach_gate,
    inspect_gate,
    item_review_digest,
    rejected_without_artifacts,
    restored_approval_artifacts,
    review_gate,
    review_revision,
    reviewed_item_hashes,
    snapshot_rejected_artifacts,
    snapshot_rejected_item,
    verify_reviewed_items,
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
    BuiltinCheck,
    ChannelSettings,
    Config,
    Foreach,
    ResolvedDependency,
    ResolvedPipeline,
    RubricSeverities,
    Stage,
    StrictModel,
    ancestors,
    declared_checks,
    is_review_stage,
    load_pipeline,
    resolve_used_file,
    select_dependencies,
    stage_dependencies,
    storyboard_draw_stage,
)
from reel.playback import PlaybackPlan, PlaybackResult, playback_review
from reel.positioning import (
    BoundaryReview,
    active_g1_revision,
    approve_g1,
    positioning_lock,
    read_active_g1,
    read_approved_positioning,
)
from reel.stage_environment import (
    IN_STAGE_ENV,
    PENDING_COMMAND_FILE,
    CommandCleanupError,
    CommandGeneration,
    CompletedCommandInterrupt,
    command_group_is_drained,
    command_pid_namespace,
    require_outside_stage,
    run_command_process,
)
from reel.storage import write_atomically
from reel.video_evidence import Evidence

type StageStatus = Literal["pending", "running", "failed", "complete"]
type BoundaryDecision = Literal["continued", "held", "revised"]
type BoundaryStatus = BoundaryDecision | Literal["pending", "missing"]

REMEDIATION_GATES = {"g2", "g3"}

REVIEW_DEFECTS_ENV = "REEL_REVIEW_DEFECTS"
COMMAND_TIMEOUT_SECONDS = 45 * 60


class VideoSettings(Config):
    pipeline: str
    params: dict[Name, VideoParam] = Field(default_factory=dict)


class AttemptState(StrictModel):
    status: StageStatus = "pending"
    failures: int = Field(default=0, ge=0)
    error: str | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)
    fingerprint: Sha256Hex | None = None
    attempt_fingerprint: Sha256Hex | None = None


class StageState(AttemptState):
    items: dict[Name, AttemptState] = Field(default_factory=dict)
    active_items: list[Name] | None = None
    unverified_items: list[Name] = Field(default_factory=list)


class G1Change(StrictModel):
    previous_revision: G1Revision
    revision: G1Revision
    changed_at: AwareDatetime
    return_to: Name


class Handoff(StrictModel):
    handed_off_at: AwareDatetime
    g1_revision: G1Revision | None
    g3_revision: Sha256Hex
    stage: Name
    artifact: Name
    path: str
    sha256: Sha256Hex


class BoundaryRuling(StrictModel):
    review: UUID
    cohort: UUID
    decision: BoundaryDecision


class VideoState(StrictModel):
    # Gate records are optional for videos created before pipeline gates.
    schema_version: Literal[1, 2]
    g1_revision: G1Revision | None = None
    g1_history: list[G1Change] = Field(default_factory=list)
    handoff: Handoff | None = None
    video_id: UUID | None = None
    boundary_decisions: list[BoundaryRuling] = Field(default_factory=list)
    boundary_return_to: Literal["g2", "g3"] | None = None
    stages: dict[Name, StageState]
    check_results: dict[str, CheckResult] = Field(default_factory=dict)
    gates: dict[Name, GateState] = Field(default_factory=dict)

    @classmethod
    def load(cls, video: Path) -> Self:
        path = video / "state.json"
        return cls.parse(path.read_bytes(), path)

    @classmethod
    def parse(cls, contents: bytes, path: Path) -> Self:
        try:
            state = cls.model_validate_json(contents)
            if state.schema_version == 1 and any(
                stage.items or stage.active_items is not None or stage.unverified_items
                for stage in state.stages.values()
            ):
                raise ReelError(f"Unexpected foreach state in v1 state file {path}.")
            return state
        except ValidationError as error:
            raise ReelError(f"Invalid state in {path}: {error}") from error

    def save(self, video: Path) -> None:
        staging = video / ".staging"
        staging.mkdir(exist_ok=True)
        write_atomically(video / "state.json", self.contents(), staging=staging)

    def contents(self) -> bytes:
        exclude = set()
        if self.g1_revision is None:
            exclude.add("g1_revision")
        if not self.g1_history:
            exclude.add("g1_history")
        if self.handoff is None:
            exclude.add("handoff")
        if self.video_id is None:
            exclude.add("video_id")
        if not self.boundary_decisions:
            exclude.add("boundary_decisions")
        if self.boundary_return_to is None:
            exclude.add("boundary_return_to")
        if not self.check_results:
            exclude.add("check_results")
        if not self.gates:
            exclude.add("gates")
        gate_exclusions: dict[str, dict[str, bool | set[str]]] = {}
        for name, gate in self.gates.items():
            # Leave out unset fields so state written before them stays byte-identical.
            fields = {"rejection_pending"} if not gate.rejection_pending else set()
            if gate.approved_items is None:
                fields.add("approved_items")
            if gate.approved_output is None:
                fields.add("approved_output")
            if not gate.approval_history:
                fields.add("approval_history")
            if not gate.g1_generation:
                fields.add("g1_generation")
            if not gate.rejected_items:
                fields.add("rejected_items")
            if gate.cross_review is None:
                fields.add("cross_review")
            gate_fields: dict[str, bool | set[str]] = dict.fromkeys(fields, True)
            if gate.last_rejection is not None and not gate.last_rejection.g1_generation:
                gate_fields["last_rejection"] = {"g1_generation"}
            if gate.cross_review is not None:
                unset_review = {
                    field
                    for field in (
                        "media_revision",
                        "waived_media_revision",
                        "reviews",
                        "approved_counts",
                        "pending_defects",
                    )
                    if getattr(gate.cross_review, field) is None
                }
                if not gate.cross_review.repair_promoted:
                    unset_review.add("repair_promoted")
                if unset_review:
                    gate_fields["cross_review"] = unset_review
            if gate_fields:
                gate_exclusions[name] = gate_fields
        stage_exclusions = {}
        for name, stage in self.stages.items():
            fields = {"items", "active_items"} if stage.active_items is None and not stage.items else set()
            if not stage.unverified_items:
                fields.add("unverified_items")
            if fields:
                stage_exclusions[name] = fields
        contents = (
            self.model_dump_json(
                indent=2,
                exclude={
                    "gates": gate_exclusions,
                    "stages": stage_exclusions,
                    **dict.fromkeys(exclude, True),
                },
            )
            + "\n"
        )
        return contents.encode("utf-8")


def stage_action(
    progress: AttemptState, max_retries: int, *, stale: bool = False, failures: int | None = None
) -> Literal["skip", "run", "exhausted"]:
    if progress.status == "complete" and stale:
        return "run"
    if progress.status == "complete":
        return "skip"
    if (progress.failures if failures is None else failures) > max_retries:
        return "exhausted"
    return "run"


def _stage_retry_failures(progress: AttemptState, *, same_inputs: bool, reviewer: bool) -> int:
    # A reviewer can also discard legacy failures with no recorded inputs.
    if not same_inputs and (progress.attempt_fingerprint is not None or reviewer):
        return 0
    return progress.failures


def _review_attempt_cap(
    stage: Stage, record: CrossReviewState | None, *, reviewer: bool
) -> Literal["run_cap", "round_cap"] | None:
    if record is None or not isinstance(stage, AgentStage):
        return None
    if record.runs >= MAX_RUNS:
        return "run_cap"
    if (reviewer or isinstance(stage.review, list)) and (record.reviews or 0) >= MAX_REVIEWS:
        return "round_cap"
    return None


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
            rules = ["/.staging/", *media_ignore_rules(resolved.stages)]
            (draft / ".gitignore").write_text("\n".join(rules) + "\n", encoding="utf-8")
            with positioning_lock(root):
                active = read_active_g1(root)
                if active is None or active.revision != revision:
                    revision = active_g1_revision(root)
                VideoState(
                    schema_version=2 if any(stage.foreach for stage in resolved.stages) else 1,
                    g1_revision=revision,
                    video_id=uuid4(),
                    stages={
                        stage.id: StageState(active_items=[] if stage.foreach else None)
                        for stage in resolved.stages
                    },
                ).save(draft)
                draft.rename(video)


def media_ignore_rules(stages: tuple[Stage, ...]) -> Iterator[str]:
    for stage in stages:
        if not stage.produces_media:
            continue
        if stage.foreach:
            yield f"/artifacts/{stage.id}/items/"
            continue
        for path in official_paths(stage).values():
            literal = "".join("\\" + char if char in r"\*?[] " else char for char in path.as_posix())
            yield f"/{literal}"


def find_video(root: Path, name: str) -> Path:
    video = video_path(root, name)
    if video.is_symlink():
        raise ReelError(f"Video {name!r} must not use a symbolic link.")
    if not video.is_dir():
        raise ReelError(f"Unknown video {name!r}.")
    return video


def _channel_video(root: Path, name: str) -> Path:
    return channel_path(root, find_video(root, name))


def _read_video_state(video: Path) -> VideoState:
    path = independent_file(video / "state.json", "Video state")
    return VideoState.parse(path.read_bytes(), path)


def _video_states(root: Path) -> Iterator[tuple[Name, VideoState]]:
    directory = channel_path(root, root / "videos")
    if not directory.exists():
        return
    for entry in sorted(directory.iterdir()):
        if entry.is_symlink():
            raise ReelError(f"Video entry must not use a symbolic link: {entry}.")
        if not entry.is_dir() or not ((entry / "video.yaml").exists() or (entry / "state.json").exists()):
            continue
        yield entry.name, _read_video_state(find_video(root, entry.name))


def _assign_video_id(state: VideoState) -> bool:
    """Return whether the next locked save needs to publish a new identity."""
    if state.video_id is not None or state.handoff is not None:
        return False
    state.video_id = uuid4()
    return True


def _ensure_video_id(video: Path, state: VideoState) -> None:
    if _assign_video_id(state):
        state.save(video)


def _legacy_enrollment_state(video: Path, locks: ExitStack) -> VideoState:
    # Never wait for a video while holding the positioning lock.
    try:
        locks.enter_context(lock_video(video, wait_for_probes=False))
    except _VideoBusyError:
        # The lock holder may have published its identity since the scan.
        state = _read_video_state(video)
        if state.video_id is None and state.handoff is None:
            raise
        return state
    return _read_video_state(video)


def _unhanded_videos(
    root: Path, previous: BoundaryReview | None
) -> tuple[dict[UUID, Name], dict[UUID, UUID]]:
    unhanded: dict[UUID, Name] = {}
    # A missing video's decisions live with it. Keep its last cohort until it returns.
    absent = previous.absent.copy() if previous else {}
    if previous:
        absent.update(dict.fromkeys(previous.videos, previous.id))

    def enroll(name: Name, state: VideoState) -> None:
        if state.video_id is None:
            return  # Legacy handoff without a cohort identity.
        absent.pop(state.video_id, None)
        if state.handoff is not None:
            return
        if previous and _review_blocks(_review_status(previous, state)):
            raise ReelError("A G1 boundary review is still open. Run reel g1 review.")
        unhanded[state.video_id] = name

    legacy: list[Name] = []
    for name, state in _video_states(root):
        if state.video_id is None and state.handoff is None:
            legacy.append(name)
        else:
            enroll(name, state)

    # A refused tightening must not invalidate a prepared upgrade's exact backup.
    with ExitStack() as locks:
        pending: list[tuple[Path, VideoState]] = []
        for name in legacy:
            video = _channel_video(root, name)
            state = _legacy_enrollment_state(video, locks)
            if _assign_video_id(state):
                pending.append((video, state))
            enroll(name, state)
        for video, state in pending:
            state.save(video)
    return unhanded, absent


def apply_channel_g1(
    root: Path, revision: str, owner: str, *, tightens_from: str | None
) -> BoundaryReview | None:
    return approve_g1(
        root,
        revision,
        owner,
        tightens_from=tightens_from,
        review_cohort=lambda previous: _unhanded_videos(root, previous),
    )


def _active_boundary_review(root: Path) -> BoundaryReview | None:
    active = read_active_g1(root)
    return active.boundary_review if active else None


def _review_status(review: BoundaryReview, state: VideoState) -> BoundaryStatus:
    last = state.boundary_decisions[-1] if state.boundary_decisions else None
    if last and last.review == review.id:
        return last.decision
    if state.handoff is not None or state.video_id is None:
        return "missing"
    if last and last.decision == "held":
        return "held"
    if state.video_id in review.videos or state.boundary_return_to is not None:
        return "pending"
    cohort = review.absent.get(state.video_id)
    if cohort is not None and (last is None or last.cohort != cohort):
        return "pending"
    return "missing"


def _record_boundary_decision(review: BoundaryReview, state: VideoState, decision: BoundaryDecision) -> None:
    if state.video_id is None:
        raise ReelError("Cannot record a boundary decision without a video ID.")
    cohort = review.absent.get(state.video_id, review.id)
    state.boundary_decisions.append(BoundaryRuling(review=review.id, cohort=cohort, decision=decision))


def boundary_review_status(root: Path) -> tuple[BoundaryReview | None, list[tuple[Name, BoundaryStatus]]]:
    with positioning_lock(root):
        review = _active_boundary_review(root)
        if review is None:
            return None, []
        members: dict[Name, BoundaryStatus] = dict.fromkeys(review.videos.values(), "missing")
        for name, state in _video_states(root):
            status = _review_status(review, state)
            if status != "missing":
                members[name] = status
        return review, list(members.items())


def _review_blocks(status: BoundaryStatus) -> bool:
    return status in {"pending", "held"}


def _require_boundary_clear(root: Path, name: str, state: VideoState) -> None:
    review = _active_boundary_review(root)
    if review is not None and _review_blocks(_review_status(review, state)):
        raise ReelError(f"Video {name!r} is blocked by G1 boundary review {review.id}. Run reel g1 review.")


def _boundary_member(root: Path, name: str, review_id: str, state: VideoState) -> BoundaryReview:
    review = _active_boundary_review(root)
    if review is None or str(review.id) != review_id:
        raise ReelError("That is not the current boundary review. Run reel g1 review.")
    if _review_status(review, state) == "missing":
        raise ReelError(f"Video {name!r} is not in G1 boundary review {review_id}.")
    return review


def _require_remediable_video(root: Path, video: Path, state: VideoState) -> None:
    if state.g1_revision is None:
        raise ReelError("Cannot hold a video without a recorded G1 revision.")
    settings = VideoSettings.read(independent_file(video / "video.yaml", "Video settings"))
    pipeline = video_pipeline(root, settings, state, validate_checks=False)
    if not any(stage.gate in REMEDIATION_GATES for stage in pipeline.stages):
        raise ReelError("Cannot hold a video without a g2 or g3 gate to reopen.")


def review_boundary_videos(
    root: Path, review_id: str, names: tuple[str, ...], decision: Literal["held", "continued"]
) -> Iterator[tuple[str, str | None]]:
    """Apply explicit decisions individually so interrupted batches can be retried."""
    require_outside_stage("Cannot decide a G1 boundary review")
    for name in dict.fromkeys(names):
        try:
            video = _channel_video(root, name)
            with shared_packs_lock(root), lock_video(video), positioning_lock(root):
                state = _read_video_state(video)
                review = _boundary_member(root, name, review_id, state)
                status = _review_status(review, state)
                if status != decision:
                    if status != "pending":
                        raise ReelError(f"Video {name!r} is already {status} in this review.")
                    if decision == "held":
                        _require_remediable_video(root, video, state)
                    _record_boundary_decision(review, state, decision)
                    state.save(video)
        except (ReelError, OSError) as error:
            yield name, str(error)
        else:
            yield name, None


def video_pipeline(
    root: Path, settings: VideoSettings, state: VideoState, *, validate_checks: bool
) -> ResolvedPipeline:
    pipeline = load_pipeline(root, settings.pipeline, validate_checks=validate_checks)
    if set(state.stages) != {stage.id for stage in pipeline.stages}:
        raise ReelError("The pipeline's stages do not match this video's recorded state.")
    if state.schema_version == 1 and any(stage.foreach for stage in pipeline.stages):
        raise ReelError("This v1 video cannot use foreach. Restore its previous pipeline or run reel new.")
    for stage in pipeline.stages:
        recorded = state.stages[stage.id].active_items is not None
        if recorded != (stage.foreach is not None):
            raise ReelError(
                f"Stage {stage.id!r} changed its foreach configuration. Restore its pipeline or run reel new."
            )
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
                lock_exclusively(fd)
                _recover_pending_command(video_dir, staging)
            except (BlockingIOError, _VideoBusyError) as error:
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


def _product_paths(stage: Stage, review: GateReview) -> dict[str, Path]:
    return {name: path for name, path in review.paths.items() if not stage.produces[name].diagnostic}


def _storyboard_is_current(video: Path, stage: Stage, progress: StageState) -> bool:
    if progress.status != "complete":
        return False
    # A mixed diagnostic pair needs a rejection decision, not automatic recollection.
    # Let stage_gate_review inspect the pair while the producer fingerprint is current.
    if stage.has_diagnostics:
        return True
    if missing_artifacts(video, official_paths(stage).values()):
        return False
    hashes = inspect_artifacts(Promotion(video, stage.id).destination, stage.produces)
    return progress.artifacts == promoted_hashes(stage, hashes)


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
    output. That prevents a new approval but does not bypass artifact recovery.
    """
    stage = pipeline.stages[index]
    if stage.gate is None:
        return None
    storyboard = storyboard_draw_stage(stage, pipeline.stages) is not None
    downstream_started = not storyboard and any(
        state.stages[later.id].status != "pending"
        for later in pipeline.stages[index + 1 :]
        if later.id not in stage.review_chain
    )
    if storyboard:
        current = current and _storyboard_is_current(video, stage, state.stages[stage.id])
    reviewed = recorded_review(state, stage)
    record = gate_record(state, stage)
    media_current = False
    if isinstance(stage.review, list) and reviewed is not None:
        # Freeze a review only for the actual media it judged, independently of the rubric.
        if record is not None and record.pending_defects:
            media_current = repair_media_matches(video, pipeline, stage, record)
        else:
            media_current = (
                reviewed.media is not None and video_review_media(video, pipeline, stage) == reviewed.media
            )
        review_clear = review_clear and media_current
        if not media_current:
            current = False
    capped = run_capped(state, stage, current=current)
    retained_review = isinstance(stage.review, list) and video_repair_retains_review(record)
    failed_text_repair = text_repair_failed(stage, record)
    retained = failed_text_repair or (
        retained_review
        and media_current
        and record is not None
        and valid_repair_targets(video, pipeline, state, stage, record.pending_defects or ())
    )
    approval_block = None
    if video_repair_needs_rejection(stage, record):
        approval_block = "The promoted video repair has no successful review"
    elif retained_review and not media_current:
        approval_block = "The current media no longer matches the reviewed revision"
    elif retained_review and not retained:
        approval_block = "The saved video repair cannot be verified against the reviewed evidence"
    elif capped and not retained:
        approval_block = (
            f"The cap of agent runs was reached before stage {stage.id!r} made anything to review"
        )
    gate = state.gates.get(stage.gate, GateState())
    review = review_gate(
        video,
        stage,
        gate,
        complete=retained or (state.stages[stage.id].status == "complete" and review_clear),
        reachable=reachable,
        downstream_started=downstream_started,
        current=current or retained,
        reviewed=reviewed,
        approval_block=approval_block,
    )
    if review.status == "upcoming" and stage.has_diagnostics:
        # No verified promotion is available for this producer yet.
        return replace(review, paths=_product_paths(stage, review))
    if review.artifact_hashes and stage.has_diagnostics:
        promoted = state.stages[stage.id].artifacts
        for name, digest in promoted_hashes(stage, review.artifact_hashes).items():
            if digest == promoted.get(name):
                continue
            # A mixed pair has no approvable artifact revision. Rejecting it starts a fresh run.
            return replace(
                review,
                status="waiting" if reachable else "upcoming",
                paths=_product_paths(stage, review),
                revision=empty_revision(video, stage, gate.review_round, reviewed, gate.g1_generation)
                if reachable
                else None,
                error=f"{review.paths[name]} changed. Media and diagnostics need the same promotion. "
                "Restore it or reject the gate with a note and run reel tick to regenerate the pair.",
                nothing_to_approve=True,
                artifact_hashes={},
            )
    if (
        storyboard
        and review.revision is not None
        and promoted_hashes(stage, review.artifact_hashes) != state.stages[stage.id].artifacts
    ):
        return replace(review, status="upcoming", revision=None, artifact_hashes={})
    if (
        stage.gate == "g3"
        and review.status == "approved"
        and reviewed is not None
        and reviewed.file is not None
    ):
        reviewer = review_stage_of(pipeline, stage)
        if review_file_changed(video, state, reviewer):
            relative = next(iter(official_paths(reviewer).values()))
            return GateReview(
                review.id,
                review.stage,
                "blocked",
                review.paths,
                note=review.note,
                error=(
                    f"Restore the approved G3 review file at {relative} "
                    "as a regular file with its original bytes."
                ),
            )
    if failed_text_repair and review.status == "waiting":
        # Keep the draft-bound revision for reject without allowing approval of it.
        return replace(
            review,
            error="Reject the gate with a note to start a new cycle.",
            nothing_to_approve=True,
        )
    return review


def text_repair_failed(stage: Stage, record: CrossReviewState | None) -> bool:
    return isinstance(stage.review, str) and record is not None and record.escalation == "repair_failed"


def _text_repair_at_cap(stage: Stage, text_review: CrossReviewState | None) -> bool:
    return (
        text_review is not None
        and text_review.round_pending
        and isinstance(stage, AgentStage)
        and text_review.runs >= MAX_RUNS
    )


def run_capped(state: VideoState, stage: Stage, *, current: bool) -> bool:
    """Whether the run cap stopped a reviewed stage before it made current output.

    That covers a stage that never completed and one whose output is stale, so
    the owner can reject either and start a new cycle.
    """
    record = gate_record(state, stage) if stage.review is not None else None
    if record is None or record.escalation != "run_cap":
        return False
    return (
        state.stages[stage.id].status != "complete"
        or not current
        or (isinstance(stage.review, list) and record.round_pending)
    )


def video_repair_needs_rejection(stage: Stage, record: CrossReviewState | None) -> bool:
    return (
        isinstance(stage.review, list)
        and record is not None
        and record.repair_promoted
        and record.escalation is not None
    )


def video_repair_retains_review(record: CrossReviewState | None) -> bool:
    return record is not None and record.repair_stopped and not record.repair_promoted


def repair_attempt(state: VideoState, target: tuple[str, str | None]) -> AttemptState:
    stage_id, item = target
    progress = state.stages[stage_id]
    return progress.items[item] if item is not None else progress


def _promoted_review_digest(state: VideoState, reviewer_id: str) -> str | None:
    return next(iter(state.stages[reviewer_id].artifacts.values()), None)


def recorded_review(
    state: VideoState, stage: Stage, *, before_latest_acceptance: bool = False
) -> ReviewRecord | None:
    """Return the review part of a reviewed stage's gate revision.

    It uses the hash recorded when the review file was promoted, so the review
    of an approved gate stays frozen while its review stage is stale.
    A caller reconstructing the revision just before acceptance can omit its keys.
    """
    if stage.reviewer is None:
        return None
    gate = state.gates.get(stage.gate) if stage.gate is not None else None
    record = gate.cross_review if gate is not None else None
    file = _promoted_review_digest(state, stage.reviewer)
    if record is None:
        return ReviewRecord(file)
    accepted = record.accepted_defects(before_latest=before_latest_acceptance)
    if record.waived_media_revision is not None:
        return ReviewRecord(None, accepted, record.waived_media_revision)
    return ReviewRecord(file, accepted, record.media_revision)


def video_review_media(video: Path, pipeline: ResolvedPipeline, maker: Stage) -> str | None:
    reviewer = review_stage_of(pipeline, maker)
    evidence = stage_input_paths(video, pipeline)[reviewer.needs[0]]
    paths = [*official_paths(maker).values(), evidence.relative_to(video)]
    if missing_artifacts(video, paths):
        return None
    return digest_payload([artifact_hashes(video / path).official for path in paths])


def repair_media_matches(
    video: Path, pipeline: ResolvedPipeline, maker: Stage, record: CrossReviewState
) -> bool:
    if record.media_revision is None or record.waived_media_revision is not None:
        return False
    try:
        return video_review_media(video, pipeline, maker) == record.media_revision
    except (ReelError, OSError):
        # Unreadable proof must not prevent the owner from rejecting the repair.
        return False


def video_targets(state: VideoState, targets: list[Name]) -> dict[str, tuple[str, ...] | None]:
    return {
        target: tuple(items) if (items := state.stages[target].active_items) is not None else None
        for target in targets
    }


def valid_repair_targets(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, maker: Stage, defects: tuple[Defect, ...]
) -> bool:
    """A matching media digest can still carry targets saved before scene validation."""
    reviewer = review_stage_of(pipeline, maker)
    if not isinstance(reviewer, AgentStage) or not reviewer.rubric:
        return False
    targets = video_targets(state, reviewer.rubric.targets)
    try:
        evidence = Evidence.read(stage_input_paths(video, pipeline)[reviewer.needs[0]])
        for defect in defects:
            validate_video_target(defect, evidence, targets)
    except ReelError:
        return False
    return True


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
    expected = _promoted_review_digest(state, reviewer.id)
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
    accepted: tuple[AcceptedDefectKey, ...] = (),
    *,
    frozen: bool = False,
) -> tuple[Review, RubricSeverities]:
    """Read the promoted review file; defects the owner accepted no longer block.

    A frozen review is read without the current rubric's rules (ADR-0017).
    """
    if not isinstance(reviewer, AgentStage):
        raise ReelError(f"Review stage {reviewer.id!r} must be an agent stage.")
    severities = review_severities(pack_dir, reviewer)
    contents = promoted_review_bytes(video, state, reviewer)
    review = parse_review(contents, severities, frozen=frozen, promoted=True)
    return replace(
        review, accepted=accepted, video=bool(reviewer.rubric and reviewer.rubric.targets)
    ), severities


def gate_record(state: VideoState, stage: Stage) -> CrossReviewState | None:
    gate = state.gates.get(stage.gate) if stage.gate is not None else None
    return gate.cross_review if gate is not None else None


def review_stage_of(pipeline: ResolvedPipeline, maker: Stage) -> Stage:
    return next(stage for stage in pipeline.stages if stage.id == maker.reviewer)


def runs_per_round(pipeline: ResolvedPipeline, review: Review) -> int:
    agents = {stage.id for stage in pipeline.stages if isinstance(stage, AgentStage)}
    return 1 + sum(stage in agents for stage, _ in {defect.repair_target for defect in review.blocking})


def review_settled(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    *,
    reviewer_current: bool,
    reviewer_fingerprint: str | None,
) -> bool:
    """Whether the review lets the maker's gate open: clear, or escalated to the owner."""
    record = gate_record(state, maker) or CrossReviewState()
    reviewer = review_stage_of(pipeline, maker)
    if record.escalation == "reviewer_failed":
        # Exhausted retries only permit approval of the inputs that were attempted.
        return (
            reviewer_fingerprint is not None
            and state.stages[reviewer.id].attempt_fingerprint == reviewer_fingerprint
        )
    if not reviewer_current:
        return record.escalation in {"run_cap", "round_cap"}
    if record.escalation is not None:
        return True
    review, _ = official_review(video, pipeline.pack_dir, state, reviewer, record.accepted)
    return decide_review(record, review, runs_per_round(pipeline, review)) == "clear"


def recorded_gate_review(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, maker: Stage
) -> GateReview | None:
    """Recheck a recorded approval independently of the reviewer's current fingerprint."""
    gate = state.gates.get(maker.gate) if maker.gate is not None else None
    if gate is None or gate.approved_revision is None:
        return None
    return stage_gate_review(video, pipeline, state, pipeline.stages.index(maker))


def _legacy_review_inputs_match(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    reviewer: Stage,
    video_params: dict[str, VideoParam],
) -> bool:
    """Verify the rubric against the promoted review, not a later failed attempt."""
    try:
        inputs = stage_inputs(video, pipeline, reviewer, stage_input_paths(video, pipeline), video_params, {})
        promoted = state.stages[reviewer.id].fingerprint
        if inputs.fingerprint == promoted:
            return True
        # The owner may have edited the draft since the repair. Try the maker's
        # recorded output instead; any change to the rubric still fails the match.
        historical, _ = stage_fingerprint(
            reviewer,
            inputs.paths,
            inputs.params,
            inputs.used_files,
            inputs.prompt,
            inputs.dependencies,
            pack_dir=pipeline.pack_dir,
            recorded_files=state.stages[maker.id].artifacts,
        )
        return promoted == historical
    except (ReelError, OSError):
        return False


def _legacy_text_review_count(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    gate: GateState,
    record: CrossReviewState,
    video_params: dict[str, VideoParam],
    *,
    maker_failures: int | None = None,
) -> int:
    """Count only the promotions that can be attributed to this legacy gate cycle."""
    if record.escalation == "round_cap":
        return MAX_REVIEWS
    if record.escalation == "cannot_judge" and not record.rounds:
        return 1
    if not record.runs:
        return record.rounds
    reviewer = review_stage_of(pipeline, maker)
    progress = state.stages[reviewer.id]
    if not progress.artifacts:
        return record.rounds
    if record.rounds:
        # A rerun unrelated to a repair can clear the trigger without replacing
        # the cached report. After a repair, only count a provably later report.
        try:
            retained, severities = official_review(
                video, pipeline.pack_dir, state, reviewer, record.accepted, frozen=True
            )
        except (ReelError, OSError):
            return record.rounds
        trigger = record.triggered_by
        # A nonblocking report could not have triggered a repair.
        later_verdict = not retained.blocking if trigger is None else retained.verdict_key != trigger
        # The first repair-triggering report had no prior defects to resolve.
        # After later rounds, a resolved defect can already be in the cached report.
        resolved_after_first_trigger = record.rounds == 1 and any(
            defect.status == "resolved" for defect in retained.defects
        )
        # A required unjudged item always stopped repair, even before #122.
        # An unknown item could instead belong to the cached trigger itself.
        if later_verdict or resolved_after_first_trigger:
            return record.rounds + 1
        if any(item.item in severities.required for item in retained.cannot_judge):
            return record.rounds + _legacy_review_inputs_match(
                video, pipeline, state, maker, reviewer, video_params
            )
        return record.rounds
    # A failed retry retains the promoted hash. In the first cycle it cannot
    # predate an owner action. Rejection schedules the reviewer from pending.
    if gate.review_round == 0 and not gate.has_recorded_approval:
        return 1
    if gate.active_rejection_note() is not None and (rejection := gate.last_rejection) is not None:
        if progress.status == "complete":
            return 1
        # If the rejected revision had no report, the retained hash must be new.
        try:
            hashes = inspect_artifacts(Promotion(video, maker.id).destination, maker.produces)
        except (ReelError, OSError):
            return 0
        without_report = review_revision(
            video,
            maker,
            gate.review_round - 1,
            hashes,
            ReviewRecord(None, record.accepted),
            g1_generation=rejection.g1_generation,
        )
        return int(rejection.revision == without_report)
    # A failed maker spends a run but leaves the last promotion intact.
    # Compare the retained revision independently of gate readiness: the
    # report alone may be byte-identical for two different drafts.
    if progress.status != "complete" or gate.approved_revision is None:
        return 0
    try:
        revision, _, hashes = inspect_gate(video, maker, gate, recorded_review(state, maker))
        if revision is None or revision == gate.approved_revision:
            return 0
        live = stage_inputs(video, pipeline, reviewer, stage_input_paths(video, pipeline), video_params, {})
    except (ReelError, OSError):
        return 0
    if live.fingerprint != progress.fingerprint:
        return 0

    # Gate revisions include modes and outputs the reviewer never read.
    # An in-place edit is evidence only when the promoted review matches
    # changed content in a maker output that the reviewer actually consumed.
    made = state.stages[maker.id]
    if any(
        name in reviewer.needs and name in made.artifacts and digest.official != made.artifacts[name]
        for name, digest in hashes.items()
    ):
        return 1
    # Otherwise require a matching maker promotion and room for both runs
    # after known maker failures. This is a bounded inference: legacy state
    # cannot distinguish two successful runs changing only unread outputs
    # from one maker run and a fresh review with identical report bytes.
    if any(made.artifacts.get(name) != digest.official for name, digest in hashes.items()):
        return 0
    if isinstance(maker, AgentStage):
        failures = made.failures if maker_failures is None else maker_failures
        maker_runs = failures + (made.status == "running") + 1
        return int(record.runs > maker_runs)
    # Command makers do not spend agent runs. The reviewer is the only agent.
    return 1


def cross_review_summary(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    gate: GateReview,
    *,
    video_params: dict[str, VideoParam],
    reviewer_current: bool,
    show_failed_attempt: bool,
) -> CrossReviewSummary:
    """Summarise the review for status output; a review that cannot be read is reported, not fatal."""
    record = gate_record(state, maker)
    frozen = gate.status == "approved"
    legacy_reviews = None
    if (
        record is not None
        and record.reviews is None
        and not frozen
        and maker.gate is not None
        and isinstance(maker.review, str)
    ):
        legacy_reviews = _legacy_text_review_count(
            video, pipeline, state, maker, state.gates[maker.gate], record, video_params
        )
    if record is not None and record.escalation == "reviewer_failed" and not show_failed_attempt:
        # The failed attempt no longer applies; don't read findings for the old inputs.
        summary = summarize_cross_review(record, None, None, legacy_reviews=legacy_reviews)
        return replace(summary, verdict="not_reviewed", escalation=None)
    reviewer = review_stage_of(pipeline, maker)
    reviewable_revision = frozen or (gate.status == "waiting" and not gate.nothing_to_approve)
    review = severities = None
    # The stopped repair can still show the defects from the last promoted review.
    failed_text_repair = text_repair_failed(maker, record)
    escalated_video = isinstance(maker.review, list) and record is not None and record.escalation is not None
    retained_review = failed_text_repair or escalated_video
    repair_error = state.stages[maker.id].error if failed_text_repair else None
    reviewed = recorded_review(state, maker)
    try:
        if reviewed is not None and reviewed.file is not None and (reviewer_current or retained_review):
            accepted = record.accepted if record is not None else ()
            review, severities = official_review(
                video, pipeline.pack_dir, state, reviewer, accepted, frozen=frozen or retained_review
            )
            unsettled = reviewer_current and not escalated_video and review.needs_owner
            if (review.visual_binding is not None or review.unmapped) and not (
                reviewable_revision or unsettled
            ):
                if record is not None and record.escalation == "cannot_judge":
                    # The escalation belongs to the old review, not the newly upcoming revision.
                    return summarize_cross_review(record.model_copy(update={"escalation": None}), None, None)
                # A stopped repair may still explain its old defects on a reject-only gate.
                review = replace(review, visual_binding=None, visual_meaning=(), unmapped=())
        elif reviewable_revision and record is not None and record.waived_media_revision and record.reviews:
            # A waiver disclaims the old review of the media, not its already historical defects.
            prior, severities = official_review(video, pipeline.pack_dir, state, reviewer, frozen=True)
            if prior.unmapped:
                review = Review((), (), unmapped=prior.unmapped)
    except (ReelError, OSError) as error:
        summary = summarize_cross_review(record, None, None, legacy_reviews=legacy_reviews)
        return replace(summary, error=str(error), repair_error=repair_error)
    decision = None
    if review is not None and not frozen and (record is None or record.escalation is None):
        decision = decide_review(record or CrossReviewState(), review, runs_per_round(pipeline, review))
    summary = summarize_cross_review(
        record, review, severities, frozen=frozen, legacy_reviews=legacy_reviews, decision=decision
    )
    return replace(summary, repair_error=repair_error) if failed_text_repair else summary


@dataclass(frozen=True)
class StageReport:
    status: StageStatus | Literal["stale", "waiting", "missing", "blocked", "modified"]
    detail: str | None = None


@dataclass(frozen=True)
class VideoStatus:
    stages: dict[str, StageReport]
    gates: tuple[GateReview, ...] = ()
    error: str | None = None
    # A tick was changing the state, so only recorded progress is shown and no gates.
    deferred: bool = False
    g1_revision: G1Revision | None = None


def stage_input_paths(video: Path, pipeline: ResolvedPipeline) -> dict[str, Path]:
    paths = {"brief": video / "brief.md"}
    for stage in pipeline.stages:
        if stage.foreach:
            continue
        paths.update({name: video / path for name, path in official_paths(stage).items()})
    return paths


@dataclass(frozen=True)
class StageInputs:
    paths: dict[str, Path]
    params: dict[str, VideoParam]
    fingerprint: str
    used_files: dict[str, Path]
    prompt: str
    runtime_identity: bytes | None = None
    item: Item | None = None
    collections: dict[str, Collection] = field(default_factory=dict)
    dependencies: dict[str, ResolvedDependency] = field(default_factory=dict)


def stage_inputs(
    video: Path,
    pipeline: ResolvedPipeline,
    stage: Stage,
    paths: dict[str, Path],
    video_params: dict[str, VideoParam],
    collections: dict[str, Collection],
    *,
    probe_runtime: bool = True,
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
    stage_deps = select_dependencies(f"Stage {stage.id!r}", stage.dependencies, pipeline.dependencies)
    fingerprint, runtime_identity = stage_fingerprint(
        stage,
        selected,
        params,
        used_files,
        prompt,
        stage_deps,
        pack_dir=pipeline.pack_dir,
        probe_runtime=probe_runtime,
    )
    selected_collections = {}
    for name in stage.needs_collections:
        if name not in collections:
            raise ReelError(f"Stage {stage.id!r} is waiting for collection {name!r}.")
        selected_collections[name] = collections[name]
    if selected_collections:
        fingerprint = digest_payload(
            [
                fingerprint,
                {name: collection.fingerprint_data for name, collection in selected_collections.items()},
            ]
        )
    return StageInputs(
        selected,
        params,
        fingerprint,
        used_files,
        prompt,
        runtime_identity=runtime_identity,
        collections=selected_collections,
        dependencies=stage_deps,
    )


@dataclass(frozen=True)
class ItemPlan:
    inputs: StageInputs
    report: StageReport
    hashes: dict[str, ArtifactHashes] = field(default_factory=dict)


@dataclass(frozen=True)
class ForeachPlan:
    source: Path
    items: tuple[Item, ...]
    plans: dict[str, ItemPlan]
    selector: Foreach

    @property
    def hashes(self) -> dict[str, dict[str, ArtifactHashes]]:
        return {item: work.hashes for item, work in self.plans.items()}

    def collections(self, video: Path, stage: Stage) -> dict[str, Collection]:
        return {
            name: Collection(
                stage.id,
                self.source,
                self.selector,
                name,
                tuple(
                    Member(
                        item.id,
                        Promotion(video, stage.id, item.id).destination / stage.produces[name].path,
                        self.plans[item.id].hashes[name],
                    )
                    for item in self.items
                ),
                self.items,
            )
            for name in stage.produces
        }


class MissingItemArtifactError(ReelError):
    pass


def item_artifacts(video: Path, stage: Stage, item: str) -> dict[str, ArtifactHashes]:
    paths = official_paths(stage, item)
    hashes = {}
    for name, path in paths.items():
        label = f"{stage.id}[{item}].{name}"
        try:
            missing = missing_artifacts(video, (path,))
            if not missing:
                hashes[name] = artifact_hashes(video / path)
        except (ReelError, OSError) as error:
            raise ReelError(f"{label}: {error}") from error
        if missing:
            raise MissingItemArtifactError(f"{label}: missing")
    return hashes


def foreach_plan(
    video: Path,
    pipeline: ResolvedPipeline,
    stage: Stage,
    progress: StageState,
    paths: dict[str, Path],
    video_params: dict[str, VideoParam],
    *,
    approved_digest: str | None = None,
    probe_runtime: bool = True,
) -> ForeachPlan:
    foreach = stage.foreach
    if foreach is None:
        raise ReelError(f"Stage {stage.id!r} has no foreach source.")
    source = paths[foreach.artifact]
    items = read_items(video, source, foreach, approved_digest=approved_digest)
    shared = stage_inputs(video, pipeline, stage, paths, video_params, {}, probe_runtime=probe_runtime)
    plans = {}
    verified_members = set(progress.active_items or ()).difference(progress.unverified_items)
    for item in items:
        inputs = replace(
            shared, item=item, fingerprint=digest_payload([shared.fingerprint, item.model_dump()])
        )
        attempt = progress.items.get(item.id, AttemptState())
        if attempt.status != "complete":
            plans[item.id] = ItemPlan(inputs, StageReport(attempt.status, attempt.error))
            continue
        # Lookahead can verify recorded items and their gate without launching
        # a runtime identity subprocess. Dispatch still checks full currency.
        if attempt.fingerprint is None or (probe_runtime and attempt.fingerprint != inputs.fingerprint):
            plans[item.id] = ItemPlan(inputs, StageReport("stale", "Item fingerprint changed."))
            continue
        try:
            hashes = item_artifacts(video, stage, item.id)
        except ReelError as error:
            plans[item.id] = ItemPlan(
                inputs,
                StageReport(
                    "missing" if isinstance(error, MissingItemArtifactError) else "blocked", str(error)
                ),
            )
            continue
        if stage.gate is None or item.id not in verified_members:
            changed = next(
                (
                    name
                    for name, artifact in hashes.items()
                    if attempt.artifacts.get(name) != artifact.official
                ),
                None,
            )
            if changed:
                detail = f"{stage.id}[{item.id}].{changed}: modified since promotion."
                plans[item.id] = ItemPlan(inputs, StageReport("modified", detail))
                continue
        plans[item.id] = ItemPlan(inputs, StageReport("complete"), hashes)
    return ForeachPlan(source, items, plans, foreach)


def foreach_report(stage: Stage, plan: ForeachPlan, status: StageStatus) -> StageReport:
    current = plan.plans
    pending = [(item, value.report) for item, value in current.items() if value.report.status != "complete"]
    progress = f"{len(current) - len(pending)}/{len(current)} complete"
    if not pending:
        return StageReport(status, progress)
    details = []
    for item, report in pending[:5]:
        label = f"{stage.id}[{item}]"
        detail = report.detail or report.status
        details.append(detail if detail.startswith(label) else f"{label}: {report.status} ({detail})")
    if len(pending) > 5:
        details.append(f"{len(pending) - 5} more")
    return StageReport(pending[0][1].status, f"{progress}. {'; '.join(details)}")


def verify_earlier_gates(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, earlier: list[int]
) -> None:
    if not earlier:
        return
    sources = stage_input_paths(video, pipeline)
    for index in earlier:
        stage = pipeline.stages[index]
        if stage.foreach and stage.gate is not None:
            gate = state.gates[stage.gate]
            seen = read_items(video, sources[stage.foreach.artifact], stage.foreach)
            digest = collection_revision(
                video,
                stage,
                gate,
                {
                    item.id: item_review_digest(
                        reviewed_item_hashes(stage, item_artifacts(video, stage, item.id))
                    )
                    for item in seen
                },
            )
            if digest == gate.approved_revision:
                continue
            raise ReelError(f"Gate {stage.gate!r} changed during the tick.")
        previous = stage_gate_review(video, pipeline, state, index)
        if previous is not None and previous.status != "approved":
            raise ReelError(f"Gate {previous.id!r} changed during the tick. {previous.error or ''}".strip())


def plan_item_attempt(
    stage: Stage,
    item: str,
    attempt: AttemptState,
    work: ItemPlan,
    max_retries: int,
    *,
    retry: bool,
    preserve_approved_text: bool,
    video_name: str,
    compare_attempt_fingerprint: bool = True,
) -> int | Literal["exhausted"] | None:
    report = work.report
    if report.status == "complete":
        return None
    label = f"{stage.id}[{item}]"
    if report.status == "blocked":
        raise ReelError(report.detail or f"{label}: blocked.")
    if report.status == "modified" and not stage.produces_media and not retry:
        raise ReelError(f"{report.detail} Restore it or run reel tick --retry-item '{label}' {video_name}.")
    if report.status == "missing" and preserve_approved_text:
        raise ReelError(f"{report.detail}. Restore the approved artifact or start a new video.")
    if (
        retry
        or attempt.status == "complete"
        or (
            compare_attempt_fingerprint and attempt.attempt_fingerprint not in (None, work.inputs.fingerprint)
        )
    ):
        return 0
    if attempt.failures > max_retries:
        return "exhausted"
    return attempt.failures


def run_foreach(
    root: Path,
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    stage: Stage,
    paths: dict[str, Path],
    video_params: dict[str, VideoParam],
    max_retries: int,
    lock_fd: int,
    checks: StageChecks,
    warn: Callable[[str], None],
    *,
    retry: list[tuple[str, str]],
    earlier_gates: list[int],
    before_run: Callable[[], None],
    video_repair: VideoRepair | None = None,
) -> tuple[GateReview | None, dict[str, Collection]]:
    progress = state.stages[stage.id]
    gate = state.gates.get(stage.gate) if stage.gate is not None else None
    storyboard_gate = None
    approved_digest = None
    if stage.foreach is None:
        raise ReelError(f"Stage {stage.id!r} has no foreach source.")
    source = stage.foreach.artifact
    for index, prior in enumerate(pipeline.stages):
        if prior.gate is None:
            continue
        drawing = storyboard_draw_stage(prior, pipeline.stages)
        if drawing is None:
            continue
        if drawing.id == stage.id:
            storyboard_gate = state.gates.get(prior.gate)
        if source in prior.produces:
            if index not in earlier_gates:
                raise ReelError("Approve the storyboard before rendering its scenes.")
            approved_digest = state.stages[prior.id].artifacts[source]
    stopped = (
        video_repair.maker.gate if video_repair is not None and video_repair.record.repair_stopped else None
    )
    if stopped and not (storyboard_gate is not None and awaiting_positioning_gate(storyboard_gate, stage)):
        raise VideoRepairStoppedError(stopped)
    plan = foreach_plan(
        video, pipeline, stage, progress, paths, video_params, approved_digest=approved_digest
    )
    if stopped:
        # A finished redraw can supply a reopened storyboard without restarting the G3 repair.
        if foreach_report(stage, plan, progress.status).status == "complete":
            return None, plan.collections(video, stage)
        raise VideoRepairStoppedError(stopped)
    active = list(plan.plans)
    if (
        video_repair is not None
        and video_repair.maker.gate
        and any(name == stage.id and item not in plan.plans for name, item in video_repair.defects)
    ):
        # No item attempt would see this payload. Do not fall through to assembly.
        progress.active_items = active
        escalate(video, state, video_repair.maker, "repair_failed")
        raise VideoRepairStoppedError(video_repair.maker.gate)
    target = retry[0][1] if retry and retry[0][0] == stage.id else None
    if target is not None:
        selected = plan.plans.get(target)
        if selected is None:
            raise ReelError(f"Cannot retry {stage.id}[{target}]: item is absent from the foreach source.")
        if selected.report.status == "complete":
            raise ReelError(f"Cannot retry {stage.id}[{target}]: item is already complete.")
    before = set(progress.active_items or ())
    changed = progress.active_items != active
    if changed:
        for item in active:
            if item in before or (attempt := progress.items.get(item)) is None:
                continue
            attempt.failures = 0
        if gate:
            gate.rejected_items = {
                item: gate.rejected_items[item] for item in active if item in gate.rejected_items
            }
        progress.active_items = active
    # A returning result may still be missing or stale when membership is saved.
    # Keep checking its recorded hashes until it is verified or an attempt starts.
    previous_members = before.difference(progress.unverified_items)
    unverified = []
    if stage.gate is not None:
        unverified = [
            item
            for item, work in plan.plans.items()
            if item not in previous_members
            and work.report.status != "complete"
            and (attempt := progress.items.get(item)) is not None
            and attempt.status == "complete"
        ]
    verification_changed = progress.unverified_items != unverified
    progress.unverified_items = unverified
    pruned = checks.prune_items(stage.id, active)
    if changed or verification_changed or pruned:
        state.save(video)
    stage_index = pipeline.stages.index(stage)
    approved_items: set[str] = set()
    if (
        not stage.produces_media
        and gate is not None
        and gate.has_recorded_approval
        and any(state.stages[later.id].status != "pending" for later in pipeline.stages[stage_index + 1 :])
    ):
        members = (
            gate.approved_items if gate.approved_revision is not None else gate.approval_history[-1].items
        )
        # Earlier v2 records lack membership. Preserve their text conservatively.
        approved_items = set(members if members is not None else progress.items)
    ran_item = False
    for item, work in plan.plans.items():
        attempt = progress.items.setdefault(item, AttemptState())
        decision = plan_item_attempt(
            stage,
            item,
            attempt,
            work,
            max_retries,
            retry=target == item,
            preserve_approved_text=item in approved_items,
            video_name=video.name,
        )
        if decision is None:
            continue
        defects: tuple[Defect, ...] = ()
        if video_repair is not None:
            defects = video_repair.prepare_attempt(
                stage, video, pipeline, state, item=item, exhausted=decision == "exhausted"
            )
        if decision == "exhausted":
            if attempt.status == "running":
                attempt.status = progress.status = "failed"
                attempt.error = "The previous attempt was interrupted."
                state.save(video)
            raise ReelError(
                f"{stage.id}[{item}]: retries exhausted ({attempt.failures}/{max_retries + 1}): "
                f"{attempt.error}"
            )
        before_run()
        if target == item:
            retry.pop()
        if item in progress.unverified_items:
            progress.unverified_items.remove(item)
        attempt.failures = decision
        attempt.status = "running"
        attempt.attempt_fingerprint = work.inputs.fingerprint
        attempt.error = None
        progress.status = "running"
        ran_item = True
        item_gate = gate or storyboard_gate
        rejected = item_gate if item_gate is not None and item in item_gate.rejected_items else None
        _assign_video_id(state)
        state.save(video)
        promotion = Promotion(video, stage.id, item)
        guard = ArtifactGuard(video, stage.id)
        scoped_checks = replace(checks, scope=f"{stage.id}[{item}]:")
        try:
            promoted = run_stage(
                root,
                pipeline.pack_dir,
                stage,
                promotion,
                work.inputs,
                guard=guard,
                guarded=lambda: guarded_artifacts(pipeline, video, recorded_items(state)),
                state=state,
                run_budget=video_repair.record if video_repair else None,
                gate=rejected,
                lock_fd=lock_fd,
                checks=scoped_checks,
                warn=warn,
                defects=defects,
            )
            attempt.artifacts = promoted_hashes(stage, promoted)
        except CommandCleanupError as error:
            progress.status = "failed"
            _record_command_cleanup_failure(video, state, attempt, error)
            raise
        except (ReelError, OSError) as error:
            promotion.recover(committed=False)
            attempt.status = progress.status = "failed"
            if not isinstance(error, StagePrerequisiteError):
                attempt.failures += 1
            attempt.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
            if isinstance(error, OfficialArtifactsChangedError):
                rerun_changed_media(state, error.changed, stage.id)
                state.save(video)
                # Discard only after state records the failure and the media to make again.
                guard.discard()
            else:
                state.save(video)
            exhausted = "; retries exhausted" if attempt.failures > max_retries else ""
            raise ReelError(
                f"{stage.id}[{item}]: failed ({attempt.failures}/{max_retries + 1}{exhausted}): {error}"
            ) from error
        attempt.status = "complete"
        if video_repair is not None:
            video_repair.record.repair_promoted = True
        attempt.failures = 0
        attempt.fingerprint = work.inputs.fingerprint
        attempt.attempt_fingerprint = None
        if rejected is not None:
            rejected.rejected_items.pop(item, None)
        state.save(video)
        clean_committed_promotion(promotion, warn)
        plan.plans[item] = ItemPlan(work.inputs, StageReport("complete"), item_artifacts(video, stage, item))
        verify_earlier_gates(video, pipeline, state, earlier_gates)
    if changed or progress.status != "complete":
        progress.status = "complete"
        if gate:
            gate.rejected_items.clear()
        state.save(video)
    collections = plan.collections(video, stage)
    if ran_item:
        recheck_collections(video, collections)
    review = foreach_gate(video, stage, gate, plan.hashes, ready=True)
    return review, collections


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
    stages_by_id = {stage.id: stage for stage in pipeline.stages}
    paths = stage_input_paths(video, pipeline)
    collections: dict[str, Collection] = {}
    unavailable: dict[str, bool] = {}
    deferred_repairs = deferred_video_repairs(pipeline, state)
    # Review stage id -> index and currency of the stage whose gate waits for it.
    held_gates: dict[str, tuple[int, bool]] = {}
    reachable = True
    for index, stage in enumerate(pipeline.stages):
        if deferred_repairs is not None and stage.id in deferred_repairs.stages:
            unavailable.update(dict.fromkeys(stage.produces, True))
            continue
        progress = state.stages[stage.id]
        current = True
        fingerprint = None
        declared_inputs = {*stage.needs, *stage.needs_collections}
        if stage.foreach:
            declared_inputs.add(stage.foreach.artifact)
        waiting_on = sorted(declared_inputs.intersection(unavailable))
        if stage.foreach:
            gate = state.gates.get(stage.gate) if stage.gate else None
            item_hashes: dict[str, dict[str, ArtifactHashes]] = {}
            plan = None
            if waiting_on:
                report = StageReport("waiting", f"Inputs pending: {', '.join(waiting_on)}.")
            else:
                try:
                    plan = foreach_plan(video, pipeline, stage, progress, paths, video_params)
                    report = foreach_report(stage, plan, progress.status)
                    item_hashes = plan.hashes
                except (ReelError, OSError) as error:
                    report = StageReport("blocked", str(error))
            reports[stage.id] = report
            complete = report.status == "complete"
            review = foreach_gate(video, stage, gate, item_hashes, ready=complete, reachable=reachable)
            if review is not None:
                gates.append(review)
            ready = complete and (review is None or review.status == "approved")
            if ready and plan is not None:
                collections.update(plan.collections(video, stage))
            if not ready:
                unavailable.update(dict.fromkeys(stage.produces, True))
            reachable = reachable and ready
            continue
        if waiting_on:
            current = not any(unavailable[name] for name in waiting_on)
            if progress.status == "complete" or set(waiting_on).intersection(stage.needs_collections):
                grouping = {
                    name: stage_report.detail
                    for earlier in pipeline.stages[:index]
                    if (stage_report := reports[earlier.id]).status != "complete"
                    for name in earlier.produces
                }
                detail = ", ".join(
                    f"{name} ({grouping[name]})" if grouping.get(name) else name for name in waiting_on
                )
                reports[stage.id] = StageReport("waiting", f"Inputs pending: {detail}.")
        elif (
            progress.status == "complete"
            or progress.fingerprint is not None
            or (stage.id in held_gates and progress.attempt_fingerprint is not None)
        ):
            current = False
            try:
                inputs = stage_inputs(video, pipeline, stage, paths, video_params, collections)
                fingerprint = inputs.fingerprint
                current = progress.fingerprint == fingerprint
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
            held_gates[stage.review_chain[-1]] = (index, current)
            if reports[stage.id].status != "complete" or not current:
                unavailable.update(
                    dict.fromkeys(stage.produces, awaiting_revision(reports[stage.id], current, None))
                )
            continue
        gate_index, gate_current, review_clear = index, current, True
        if stage.id in held_gates:
            gate_index, gate_current = held_gates.pop(stage.id)
            maker = pipeline.stages[gate_index]
            candidate = recorded_gate_review(video, pipeline, state, maker)
            frozen = candidate is not None and candidate.status == "approved"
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
                        video,
                        pipeline,
                        state,
                        maker,
                        reviewer_current=reports[stage.id].status == "complete",
                        reviewer_fingerprint=fingerprint,
                    )
                except (ReelError, OSError) as error:
                    reports[stage.id] = StageReport("blocked", str(error))
        gated = pipeline.stages[gate_index]
        # An unfinished foreach repair normally makes later stages unreachable.
        # An escalated G3 must still let the owner reject and reset the exhausted cycle.
        record = gate_record(state, gated)
        escalated_repair = (
            isinstance(gated.review, list)
            and record is not None
            and record.round_pending
            and (record.repair_stopped or video_repair_needs_rejection(gated, record))
            and not any(
                earlier.is_active
                or (
                    (earlier_record := state.gates.get(earlier.id)) is not None
                    and awaiting_positioning_gate(
                        earlier_record, storyboard_draw_stage(stages_by_id[earlier.stage], pipeline.stages)
                    )
                    and not _storyboard_needs_repair(stages_by_id[earlier.stage], pipeline, record)
                )
                for earlier in gates
            )
        )
        review = stage_gate_review(
            video,
            pipeline,
            state,
            gate_index,
            reachable=reachable or escalated_repair,
            current=gate_current,
            review_clear=review_clear,
        )
        if review is not None and gated.review is not None:
            summary = cross_review_summary(
                video,
                pipeline,
                state,
                gated,
                review,
                video_params=video_params,
                reviewer_current=reports[stage.id].status == "complete",
                # A rejection-only gate can still show the failed review's diagnostics.
                show_failed_attempt=review_clear or review.status != "upcoming",
            )
            # Compare inputs, not stage status: damage to a report for the current
            # draft must never make that report eligible for detachment.
            if (
                isinstance(gated.review, str)
                and record is not None
                and record.escalation == "round_cap"
                and review.status == "waiting"
                and review.revision is not None
                and fingerprint is not None
                and progress.fingerprint is not None
                and progress.fingerprint != fingerprint
            ):
                review = replace(
                    review,
                    unreviewed_text_cap_revision=review.revision,
                    revision=digest_payload([review.revision, fingerprint]),
                )
            review = replace(review, cross_review=summary)
        if review is not None:
            if (
                review.id == "g3"
                and pipeline.playback is not None
                and review.artifact_hashes
                and review.revision is not None
            ):
                review = _gate_playback(video, pipeline.playback, state, gated, review, review.revision)
            gates.append(review)
        ready = reports[gated.id].status == "complete" and (review is None or review.status == "approved")
        reachable = reachable and ready
        if not ready:
            awaiting = awaiting_revision(reports[gated.id], gate_current, review)
            unavailable.update(dict.fromkeys(gated.produces, awaiting))
    return VideoStatus(reports, tuple(gates), g1_revision=state.g1_revision)


def _gate_playback(
    video: Path,
    plan: PlaybackPlan,
    state: VideoState,
    stage: Stage,
    review: GateReview,
    revision: str,
) -> GateReview:
    gate = state.gates.get(review.id)
    if review.status == "approved" and gate is not None and (record := gate.cross_review) is not None:
        # Accepting agent defects at approval can add keys to the G3 revision. The
        # owner played the same MP4 against the revision immediately before that decision.
        if record.acceptances and (latest := record.acceptances[-1]).revision == revision and latest.defects:
            reviewed = recorded_review(state, stage, before_latest_acceptance=True)
            if reviewed is not None:
                revision = review_revision(
                    video,
                    stage,
                    gate.review_round,
                    review.artifact_hashes,
                    reviewed,
                    g1_generation=gate.g1_generation,
                )
    try:
        playback = playback_review(video, plan, revision, review.paths, review.artifact_hashes)
    except (ReelError, OSError) as error:
        return replace(review, playback_error=str(error))
    return replace(review, playback=playback)


def awaiting_revision(report: StageReport, current: bool, review: GateReview | None) -> bool:
    # A later gate can show an existing approval while blocked upstream,
    # but it cannot show it as current if the upstream revision may change.
    return (
        not current
        or report.status in {"pending", "running", "failed", "missing"}
        or (review is not None and review.status == "waiting")
    )


def tick_active(video: Path) -> bool:
    staging = video / ".staging"
    if staging.is_symlink():
        raise ReelError("Video staging must not use a symbolic link.")
    try:
        descriptor = open_fd(staging / "tick.lock", O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        if not S_ISREG(fstat(descriptor).st_mode):
            raise ReelError("Video lock must be a regular file.")
        try:
            flock(descriptor, LOCK_SH | LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        close(descriptor)


def state_identity(video: Path) -> tuple[int, int, int]:
    stat = (video / "state.json").stat()
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def foreach_progress_detail(stage: str, progress: StageState) -> str:
    records = {item: progress.items.get(item, AttemptState()) for item in progress.active_items or ()}
    completed = sum(attempt.status == "complete" for attempt in records.values())
    item = next((name for name, attempt in records.items() if attempt.status == "running"), None)
    detail = f"{completed}/{len(records)} recorded complete"
    return detail if item is None else f"{detail}. {stage}[{item}]"


def deferred_status(state: VideoState) -> VideoStatus:
    reports = recorded_reports(state)
    for stage, progress in state.stages.items():
        if progress.active_items is None:
            continue
        detail = foreach_progress_detail(stage, progress)
        reports[stage] = StageReport(progress.status, f"{detail}. Tick active; verification deferred.")
    return VideoStatus(reports, deferred=True, g1_revision=state.g1_revision)


# How often `reel status` inspects a v2 video again when its state changed meanwhile.
STATUS_ATTEMPTS = 3


def video_status(root: Path, name: str) -> VideoStatus:
    video = find_video(root, name)
    for _ in range(STATUS_ATTEMPTS):
        identity = state_identity(video)
        state = VideoState.load(video)
        if state.schema_version == 2 and tick_active(video):
            return deferred_status(state)
        try:
            with shared_packs_lock(root):
                settings = VideoSettings.read(video / "video.yaml")
                pipeline = video_pipeline(root, settings, state, validate_checks=False)
                status = inspect_pipeline(video, pipeline, state, settings.params)
        except (ReelError, OSError) as error:
            status = VideoStatus(recorded_reports(state), error=str(error), g1_revision=state.g1_revision)
        if state.schema_version != 2:
            return status
        if tick_active(video):
            return deferred_status(VideoState.load(video))
        if identity != state_identity(video):
            # Another command saved the state while it was inspected; look again.
            continue
        for stage, progress in state.stages.items():
            if progress.status != "running":
                continue
            detail = status.stages[stage].detail
            if progress.active_items is not None:
                recorded = foreach_progress_detail(stage, progress)
                if detail and status.stages[stage].status != "running":
                    recorded = f"{recorded}. {detail}"
                detail = recorded
            interrupted = "Interrupted; run reel tick."
            status.stages[stage] = StageReport(
                "blocked", f"{detail.rstrip('.')}. {interrupted}" if detail else interrupted
            )
        return status
    return deferred_status(VideoState.load(video))


def show_gate(root: Path, name: str, gate: str | None) -> GateReview:
    status = video_status(root, name)
    if status.deferred:
        raise ReelError(f"Video {name!r} is being ticked; run reel gate show again when the tick ends.")
    if status.error:
        raise ReelError(status.error)
    reviews = status.gates
    for review in reviews:
        if review.id == gate or (gate is None and review.is_active):
            return review
    if gate is None:
        raise ReelError(f"Video {name!r} has no gate waiting for review.")
    raise ReelError(f"Unknown gate {gate!r} for video {name!r}.")


# `reel status` probes the video lock with a shared lock it holds for an instant
# (flock can only tell a holder by conflicting with it). A command that needs
# the lock for itself waits this long for such probes before it reports that
# the video is running.
PROBE_WAIT_SECONDS = 0.5


def lock_exclusively(fd: int) -> None:
    """Take the video lock, waiting out status probes; raise BlockingIOError if it is held."""
    deadline = monotonic() + PROBE_WAIT_SECONDS
    while True:
        try:
            flock(fd, LOCK_EX | LOCK_NB)
            return
        except BlockingIOError:
            if monotonic() >= deadline:
                raise
            sleep(0.01)


class _VideoBusyError(ReelError):
    """Another operation holds the video lock."""


def _recover_pending_command(video: Path, staging: Path) -> None:
    journal = staging / PENDING_COMMAND_FILE
    try:
        descriptor = open_fd(journal, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except FileNotFoundError:
        return
    with fdopen(descriptor, "rb") as stream:
        if not S_ISREG(fstat(stream.fileno()).st_mode):
            raise ReelError("Pending command recovery record must be a regular file.")
        record = stream.read(257)
    identity, newline, signal_record = record.partition(b"\n")
    pid, _, rest = identity.partition(b" ")
    namespace, _, rest = rest.partition(b" ")
    name, separator, token = rest.partition(b" ")
    try:
        generation = CommandGeneration.parse(namespace, token) if separator else None
    except ValueError as error:
        raise ReelError("Cannot confirm the pending command stopped: invalid generation.") from error
    if (
        len(record) > 256
        or not newline
        or signal_record not in (b"", b"killed\n")
        or not pid.isdigit()
        or len(pid) > 10
        or not 1 < int(pid) <= 2**31 - 1
        or not name.startswith(b"command-")
        or not name.removeprefix(b"command-").replace(b"_", b"").isalnum()
    ):
        raise ReelError("Cannot confirm the pending command stopped: incomplete staging recovery record.")
    scratch = staging / name.decode("ascii")
    if scratch.is_symlink():
        raise ReelError("Pending command staging must not use a symbolic link.")
    try:
        if namespace != command_pid_namespace().encode("ascii"):
            raise ReelError("The pending command belongs to a different PID namespace.")
        drained = command_group_is_drained(
            int(pid), signalled=signal_record == b"killed\n", generation=generation
        )
    except (ReelError, OSError) as error:
        raise _VideoBusyError(
            f"Video {video.name!r} is already running or cannot be confirmed stopped: {error}"
        ) from error
    if not drained:
        raise _VideoBusyError(
            f"Video {video.name!r} is already running: a previous command is still stopping."
        )
    # Leave the record in place across an interruption during deletion.
    if scratch.exists():
        discard_artifacts(scratch)
    journal.unlink()


@contextmanager
def lock_video(video: Path, *, wait_for_probes: bool = True) -> Iterator[int]:
    staging = video / ".staging"
    lock_path = staging / "tick.lock"
    if staging.is_symlink() or lock_path.is_symlink():
        raise ReelError("Video staging and its lock must not use a symbolic link.")
    staging.mkdir(exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            if wait_for_probes:
                lock_exclusively(lock.fileno())
            else:
                flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError as error:
            raise _VideoBusyError(f"Video {video.name!r} is already running.") from error
        keep_inherited_lock = False
        try:
            _recover_pending_command(video, staging)
            yield lock.fileno()
        except (KeyboardInterrupt, CommandCleanupError) as error:
            keep_inherited_lock = not isinstance(error, CompletedCommandInterrupt)
            raise
        finally:
            # An interrupted executor can still be using staging with the lock it inherited.
            if not keep_inherited_lock:
                flock(lock, LOCK_UN)


def handoff_video(root: Path, name: str) -> Handoff:
    """Freeze the current G3 approval and its final file's exact digest."""
    require_outside_stage("Cannot hand off a video")
    video = _channel_video(root, name)
    with shared_packs_lock(root), lock_video(video):
        state = _read_video_state(video)
        _require_boundary_clear(root, name, state)
        recover_promotions(video, state)
        recover_agent_guards(video, state)
        settings = VideoSettings.read(independent_file(video / "video.yaml", "Video settings"))
        pipeline = video_pipeline(root, settings, state, validate_checks=False)
        g3 = next((stage for stage in pipeline.stages if stage.gate == "g3"), None)
        if (
            g3 is None
            or g3.foreach is not None
            or not g3.produces_media
            or len(g3.produces) != 1
            or any(
                stage.id not in g3.review_chain for stage in pipeline.stages[pipeline.stages.index(g3) + 1 :]
            )
        ):
            raise ReelError("Handoff requires a terminal g3 gate with exactly one final media file.")

        artifact, relative = next(iter(official_paths(g3).items()))
        if missing_artifacts(video, (relative,)):
            raise ReelError(f"Final media is missing: {relative}.")
        independent_file(video / relative, "Final media")
        _ensure_video_id(video, state)
        status = inspect_pipeline(video, pipeline, state, settings.params)
        approved = next((review for review in status.gates if review.id == "g3"), None)
        if approved is None or approved.revision is None or approved.status != "approved":
            detail = f" {approved.error}" if approved is not None and approved.error else ""
            raise ReelError(f"Handoff requires a current approved G3 revision.{detail}")
        digest = approved.artifact_hashes[artifact].official
        if digest != state.stages[g3.id].artifacts.get(artifact):
            raise ReelError("Final media does not match the approved G3 artifact hash.")

        receipt = Handoff(
            handed_off_at=state.handoff.handed_off_at if state.handoff is not None else datetime.now(UTC),
            g1_revision=state.g1_revision,
            g3_revision=approved.revision,
            stage=g3.id,
            artifact=artifact,
            path=relative.as_posix(),
            sha256=digest,
        )
        if state.handoff is not None:
            if receipt != state.handoff:
                raise ReelError("This video has a different handoff. Use a new video to hand off again.")
            return state.handoff
        _save_boundary_guarded(root, video, state, receipt=receipt)
        return receipt


def _save_boundary_guarded(
    root: Path,
    video: Path,
    state: VideoState,
    *,
    approved_gate: str | None = None,
    receipt: Handoff | None = None,
) -> None:
    with positioning_lock(root):
        _require_boundary_clear(root, video.name, state)
        if state.boundary_return_to is not None:
            if approved_gate is None:
                raise ReelError(f"Expected an approved G3 and fresh approval of {state.boundary_return_to}.")
            if approved_gate == state.boundary_return_to:
                state.boundary_return_to = None
        if receipt is not None:
            # A receipt excludes the video from review, so attach it only after the locked check.
            state.handoff = receipt
        state.save(video)


def switch_video_g1(
    root: Path, name: str, revision: G1Revision, return_to: Name | None, *, review_id: str | None = None
) -> Name | None:
    """Pin an approved positioning revision and reopen the selected and later gates."""
    require_outside_stage("Cannot switch a video's G1 revision")
    video = _channel_video(root, name)
    with shared_packs_lock(root), lock_video(video):
        state = _read_video_state(video)
        previous = state.g1_revision
        if previous is None:
            raise ReelError(f"Video {name!r} has no recorded G1 revision to switch from.")
        remedy = None
        if review_id is not None:
            remedy = _boundary_member(root, name, review_id, state)
            if revision != remedy.target:
                raise ReelError(f"Use the tightening target revision {remedy.target}.")
            if return_to not in REMEDIATION_GATES:
                raise ReelError("Choose --return-to g2 or g3 to resolve a G1 hold.")
            status = _review_status(remedy, state)
            if status == "revised" and revision == previous:
                return None
            if status != "held":
                raise ReelError(f"Video {name!r} must be held before resolving its G1 boundary review.")
        read_approved_positioning(root, revision)
        if revision == previous and remedy is None:
            return None
        if remedy is None and state.boundary_return_to is not None:
            raise ReelError(f"First approve {state.boundary_return_to} under the required G1 revision.")

        settings = VideoSettings.read(independent_file(video / "video.yaml", "Video settings"))
        pipeline = video_pipeline(root, settings, state, validate_checks=False)
        gated = {stage.gate: stage for stage in pipeline.stages if stage.gate is not None}
        if not gated:
            raise ReelError(f"Video {name!r} has no pipeline gate to return to.")
        if return_to is None:
            if any(gate.has_recorded_approval for gate in state.gates.values()):
                raise ReelError("Choose an affected gate with --return-to after any gate has been approved.")
            return_to = next(iter(gated))
        elif return_to not in gated:
            raise ReelError(f"Unknown gate {return_to!r} for video {name!r}.")

        recover_promotions(video, state)
        recover_agent_guards(video, state)
        gates = list(gated)
        if state.boundary_return_to is not None:
            if state.boundary_return_to not in gated:
                raise ReelError(f"Missing required gate {state.boundary_return_to!r}.")
            return_to = min(return_to, state.boundary_return_to, key=gates.index)
        for gate in gates[gates.index(return_to) :]:
            if (record := state.gates.get(gate)) is None:
                state.gates[gate] = record = GateState()
            legacy_review = (
                recorded_review(state, gated[gate])
                if record.approved_revision is not None and record.approved_output is None
                else None
            )
            record.reopen_for_positioning(legacy_review=legacy_review)
        if revision != previous:
            state.g1_history.append(
                G1Change(
                    previous_revision=previous,
                    revision=revision,
                    changed_at=datetime.now(UTC),
                    return_to=return_to,
                )
            )
        state.g1_revision = revision
        if remedy is None:
            state.save(video)
        else:
            with positioning_lock(root):
                _boundary_member(root, name, str(remedy.id), state)
                _record_boundary_decision(remedy, state, "revised")
                state.boundary_return_to = "g2" if return_to == "g2" else "g3"
                state.save(video)
        return return_to


def tick_video(
    root: Path, name: str, warn: Callable[[str], None], *, retry_item: str | None = None
) -> str | None:
    video = find_video(root, name)
    with lock_video(video) as lock_fd:
        state = _read_video_state(video)
        recover_promotions(video, state)
        recover_agent_guards(video, state)
        settings = ChannelSettings.read(root / "channel.yaml")
        video_settings = VideoSettings.read(video / "video.yaml")
        pipeline = video_pipeline(root, video_settings, state, validate_checks=True)
        selection = None
        if retry_item is not None:
            stage_id, separator, item = retry_item.partition("[")
            if not separator or not item.endswith("]"):
                raise ReelError("Expected --retry-item 'stage[item]'.")
            try:
                stage_id = NAME_ADAPTER.validate_python(stage_id)
                item = NAME_ADAPTER.validate_python(item[:-1])
            except ValidationError as error:
                raise ReelError("Expected --retry-item 'stage[item]'.") from error
            if not any(stage.id == stage_id and stage.foreach for stage in pipeline.stages):
                raise ReelError(f"Unknown foreach stage {stage_id!r}.")
            selection = (stage_id, item)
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
            root,
            video,
            pipeline,
            state,
            video_settings.params,
            settings.max_retries,
            lock_fd,
            checks,
            warn,
            retry_item=selection,
        )


def record_gate_playback(
    root: Path, name: str, revision: str, criterion: str, result: PlaybackResult, reason: str
) -> None:
    require_outside_stage("Cannot record gate playback")
    video = find_video(root, name)
    with shared_packs_lock(root), lock_video(video):
        state = _read_video_state(video)
        recover_promotions(video, state)
        recover_agent_guards(video, state)
        settings = VideoSettings.read(video / "video.yaml")
        pipeline = video_pipeline(root, settings, state, validate_checks=False)
        status = inspect_pipeline(video, pipeline, state, settings.params)
        for review in status.gates:
            if review.id == "g3":
                break
            if review.status != "approved":
                raise ReelError(f"Resolve earlier gate {review.id!r} before recording G3 playback.")
        else:
            raise ReelError("This video has no G3 gate.")
        if review.status not in {"waiting", "approved"}:
            raise ReelError("G3 has no current revision for owner playback. Run reel gate show.")
        if review.playback_error is not None:
            raise ReelError(review.playback_error)
        if review.playback is None:
            raise ReelError("This G3 revision has no continuous playback criteria.")
        review.playback.record(
            video, revision, criterion, result, reason, approved=review.status == "approved"
        )


def _require_gate_playback(review: GateReview) -> None:
    if review.playback_error is not None:
        raise ReelError(review.playback_error)
    if review.playback is not None:
        review.playback.require_recorded()


def decide_gate(
    root: Path,
    name: str,
    gate: str,
    revision: str,
    warn: Callable[[str], None],
    *,
    note: str | None = None,
    accept_reason: str | None = None,
    item: str | None = None,
) -> None:
    """Approve or reject the waiting gate; `item` narrows a storyboard rejection."""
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
        state = _read_video_state(video)
        if note is None:
            _require_boundary_clear(root, name, state)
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
        drawing = storyboard_draw_stage(stage, pipeline.stages)
        if drawing is not None and review.nothing_to_approve:
            if item is not None:
                raise ReelError("Reject the mismatched storyboard without --item to regenerate the pair.")
        elif item is not None or (drawing is not None and note is not None):
            if item is None or drawing is None or note is None:
                raise ReelError("Reject a storyboard with --item 'draw[scene-id]' and a note.")
            _reject_storyboard_item(video, state, stage, drawing, gate, revision, item, note)
            return
        acceptance = None
        if note is None:
            _require_gate_playback(review)
            acceptance = review_acceptance(video, pipeline, state, stage, status, gate, accept_reason)
        if stage.foreach:
            decide_foreach_gate(root, video, pipeline, state, stage, gate, revision, note, lock_fd, warn)
            return
        if note is None:
            _ensure_video_id(video, state)
        record = state.gates.setdefault(gate, GateState())
        progress = state.stages[stage.id]
        artifact_revision = review.unreviewed_text_cap_revision or revision
        if note is not None:
            record.last_rejection = GateRejection(
                revision=artifact_revision, note=note, g1_generation=record.g1_generation
            )
            record.rejection_pending = True
            record.archive_approval()
            record.review_round += 1
            record.error = None
            record.error_revision = None
            # An owner action starts a new cross-review cycle (ADR-0017).
            if record.cross_review is not None:
                reset_video_repair_attempts(pipeline, state, stage)
                record.cross_review.reset_cycle()
                if isinstance(stage.review, str):
                    record.cross_review.reviews = 0
            reset_review_attempts(state, stage, rerun=True)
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
                hashes = check_reviewed_artifacts(
                    video,
                    stage,
                    record,
                    artifact_revision,
                    checks,
                    lock_fd,
                    warn,
                    reviewed=recorded_review(state, stage),
                )
                produced = promoted_hashes(stage, hashes)
                if stage.has_diagnostics and produced != progress.artifacts:
                    raise ReelError("The media and diagnostics must come from the same promotion.")
                current_settings = VideoSettings.read(video / "video.yaml")
                current = video_pipeline(root, current_settings, state, validate_checks=False)
                if (
                    pipeline.pack_dir != current.pack_dir
                    or pipeline.stages != current.stages
                    or pipeline.playback != current.playback
                ):
                    raise ReelError("The pipeline changed during approval checks. Run reel gate show again.")
                current_status = inspect_pipeline(video, current, state, current_settings.params)
                current_review = next((item for item in current_status.gates if item.is_active), None)
                if current_review is None or current_review.id != gate or current_review.revision != revision:
                    raise ReelError("The review changed during approval checks. Run reel gate show again.")
                _require_gate_playback(current_review)
                if current_review.unreviewed_text_cap_revision is None:
                    verify_review_unchanged(video, pipeline, state, stage)
            except (ReelError, OSError) as error:
                record.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
                record.error_revision = artifact_revision
                state.save(video)
                raise
            progress.artifacts = produced
            if drawing is not None and record.approved_revision != revision:
                record.archive_approval()
            record.approved_revision = revision
            record.approved_output = approval_output_digest(stage, progress.fingerprint, hashes)
            record.error = None
            record.error_revision = None
            reset_review_attempts(state, stage, rerun=False)
            if record.cross_review is not None:
                cross_review = record.cross_review
                if acceptance is not None and video_repair_retains_review(cross_review):
                    for defect in cross_review.pending_defects or ():
                        attempt = repair_attempt(state, defect.repair_target)
                        attempt.status = "complete"
                        attempt.failures = 0
                        attempt.error = None
                        attempt.attempt_fingerprint = None
                if isinstance(stage.review, list):
                    cross_review.approved_counts = ReviewCounts(
                        rounds=cross_review.rounds, reviews=cross_review.reviews or 0, runs=cross_review.runs
                    )
                elif (summary := current_review.cross_review) is not None:
                    cross_review.approved_counts = ReviewCounts(
                        rounds=summary.rounds, reviews=summary.reviews, runs=summary.runs
                    )
                    # A legacy cycle may not yet have persisted a review count.
                    cross_review.reviews = summary.reviews
                cross_review.reset_cycle()
                if acceptance is not None:
                    if current_review.unreviewed_text_cap_revision is not None:
                        # The owner waived review of this draft, not the earlier report.
                        reviewer = review_stage_of(current, stage)
                        state.stages[reviewer.id] = StageState()
                    # The accepted defects are part of the revision this approval holds.
                    record.cross_review.acceptances.append(acceptance)
                    approved, _, _ = inspect_gate(video, stage, record, recorded_review(state, stage))
                    acceptance.revision = record.approved_revision = approved or revision
        if note is None:
            _save_boundary_guarded(root, video, state, approved_gate=gate)
        else:
            state.save(video)


def _reject_storyboard_item(
    video: Path,
    state: VideoState,
    stage: Stage,
    drawing: Stage,
    gate: str,
    revision: str,
    target: str,
    note: str,
) -> None:
    name, separator, suffix = target.partition("[")
    if name != drawing.id or not separator or not suffix.endswith("]"):
        raise ReelError(f"Choose --item '{drawing.id}[scene-id]' from the current storyboard.")
    item = suffix[:-1]
    progress = state.stages[drawing.id]
    if item not in (progress.active_items or ()):
        raise ReelError(f"{drawing.id}[{item}] is not an item in the current storyboard.")
    attempt = progress.items[item]
    hashes = item_artifacts(video, drawing, item)
    if attempt.status != "complete" or attempt.artifacts != {
        name: value.official for name, value in hashes.items()
    }:
        raise ReelError("The drawing changed. Run reel gate show again.")
    record = state.gates.setdefault(gate, GateState())
    record.archive_approval()
    record.last_rejection = GateRejection(revision=revision, note=note, g1_generation=record.g1_generation)
    record.rejected_items = {item: item_review_digest(reviewed_item_hashes(drawing, hashes))}
    record.review_round += 1
    record.error = record.error_revision = None
    attempt.status = progress.status = state.stages[stage.id].status = "pending"
    attempt.failures = 0
    attempt.error = None
    attempt.attempt_fingerprint = None
    state.save(video)


def reset_review_attempts(state: VideoState, stage: Stage, *, rerun: bool) -> None:
    """Give a reviewed stage's review stage fresh attempts for the new gate cycle.

    After a rejection it runs again even if the maker makes the same output, so
    the new cycle can apply the owner's note. After an approval it keeps its
    status, frozen with the gate, but a later cycle starts with full retries.
    """
    if stage.reviewer is None:
        return
    progress = state.stages[stage.reviewer]
    progress.failures = 0
    progress.attempt_fingerprint = None
    if rerun:
        # Scheduled even if the maker's output does not change, so the owner's note
        # reaches a fresh review. The recorded review hash stays until it runs, so
        # the rejected revision can still be checked when the maker reruns.
        progress.status = "pending"
        progress.error = None


def _verify_waived_review_history(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, stage: Stage
) -> None:
    record = gate_record(state, stage)
    if record is None or record.waived_media_revision is None or not record.reviews:
        return
    # The waiver applies to current media, not the promoted review that may hold history.
    reviewer = review_stage_of(pipeline, stage)
    try:
        promoted_review_bytes(video, state, reviewer)
    except (ReelError, OSError) as error:
        path = next(iter(official_paths(reviewer).values()))
        raise ReelError(f"Restore the last promoted video review ({path}) before approving.") from error


def verify_review_unchanged(video: Path, pipeline: ResolvedPipeline, state: VideoState, stage: Stage) -> None:
    """Refuse an approval whose review file changed while the approval checks ran.

    The verdict and any accepted defects were computed from bytes that matched
    the hash recorded at promotion, so the file must still match that hash.
    """
    reviewed = recorded_review(state, stage)
    if reviewed is None or reviewed.file is None:
        _verify_waived_review_history(video, pipeline, state, stage)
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
    if stage.reviewer is None or record is None or escalation is None:
        raise ReelError(f"Gate {gate!r} has no review issues to accept. Approve without --accept-defects.")
    _verify_waived_review_history(video, pipeline, state, stage)
    defects: list[AcceptedDefectKey] = []
    reviewer = review_stage_of(pipeline, stage)
    video_review = isinstance(stage.review, list)
    reviewed = recorded_review(state, stage)
    if (
        reviewed is not None
        and reviewed.file is not None
        and (video_review or status.stages[reviewer.id].status == "complete")
    ):
        review, _ = official_review(
            video, pipeline.pack_dir, state, reviewer, record.accepted, frozen=video_review
        )
        keys = [defect.key(video=video_review) for defect in review.blocking]
        unique = {tuple(key.as_list()): key for key in keys}
        defects = [unique[name] for name in sorted(unique)]
    return Acceptance(revision="", reason=accept_reason, escalation=escalation, defects=defects)


def rerun_changed_media(state: VideoState, changed: tuple[GuardedArtifact, ...], agent_stage_id: str) -> None:
    for artifact in changed:
        if artifact.media and artifact.stage in state.stages:
            stage_progress = state.stages[artifact.stage]
            # An item's media is made again by its own item, not by the whole foreach stage.
            progress = stage_progress if artifact.item is None else stage_progress.items.get(artifact.item)
            if progress is not None and progress.status == "complete":
                progress.status = "pending"
                progress.error = f"Stage {agent_stage_id!r} changed {artifact.path}; it runs again."


def recorded_items(state: VideoState) -> dict[str, list[str]]:
    return {stage_id: list(progress.items) for stage_id, progress in state.stages.items() if progress.items}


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


def decide_foreach_gate(
    root: Path,
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    stage: Stage,
    gate_id: str,
    revision: str,
    note: str | None,
    lock_fd: int,
    warn: Callable[[str], None],
) -> None:
    parameters = VideoSettings.read(video / "video.yaml").params
    progress = state.stages[stage.id]
    paths = stage_input_paths(video, pipeline)
    plan = foreach_plan(video, pipeline, stage, progress, paths, parameters)
    complete = foreach_report(stage, plan, progress.status).status == "complete"
    review = foreach_gate(video, stage, state.gates.get(gate_id), plan.hashes, ready=complete)
    if review is None or review.status != "waiting" or review.revision != revision:
        raise ReelError("The review changed. Run reel gate show again.")
    if note is None:
        _ensure_video_id(video, state)
    gate = state.gates.setdefault(gate_id, GateState())
    hashes = {item: reviewed_item_hashes(stage, value) for item, value in plan.hashes.items()}
    if note is not None:
        gate.last_rejection = GateRejection(revision=revision, note=note)
        gate.rejected_items = {item: item_review_digest(value) for item, value in hashes.items()}
        gate.archive_approval()
        gate.review_round += 1
        gate.error = gate.error_revision = None
        for item in hashes:
            attempt = progress.items[item]
            attempt.status = "pending"
            attempt.failures = 0
            attempt.error = None
        progress.status = "pending"
        state.save(video)
        return

    channel = ChannelSettings.read(root / "channel.yaml")
    declarations = (*declared_checks(root, "channel", channel.checks), *pipeline.checks)
    checks = StageChecks(root, pipeline.pack_dir, declarations, state.check_results, blocking_only=True)
    try:
        verify_reviewed_items(video, stage, hashes, checks, lock_fd, warn)
        settings = VideoSettings.read(video / "video.yaml")
        latest = video_pipeline(root, settings, state, validate_checks=False)
        if pipeline.pack_dir != latest.pack_dir or pipeline.stages != latest.stages:
            raise ReelError("The pipeline changed during approval checks. Run reel gate show again.")
        current = inspect_pipeline(video, latest, state, settings.params)
        active = next((value for value in current.gates if value.is_active), None)
        if active is None or active.id != stage.gate or active.revision != revision:
            raise ReelError("The review changed during approval checks. Run reel gate show again.")
        for item, expected in hashes.items():
            replace(checks, scope=f"{stage.id}[{item}]:").verify_current_passes(stage, expected)
    except (ReelError, OSError) as error:
        gate.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
        gate.error_revision = revision
        state.save(video)
        raise
    for item, value in hashes.items():
        progress.items[item].artifacts = {name: digest.official for name, digest in value.items()}
    gate.approved_revision = revision
    gate.approved_items = list(hashes)
    gate.error = gate.error_revision = None
    _save_boundary_guarded(root, video, state, approved_gate=stage.gate)


def recover_promotions(video: Path, state: VideoState) -> None:
    for stage_id, progress in state.stages.items():
        for item, attempt in progress.items.items():
            Promotion(video, stage_id, item).recover(committed=attempt.status == "complete")
        if progress.active_items is not None:
            continue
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


def _preflight_stages(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    video_params: dict[str, VideoParam],
    max_retries: int,
    first: int,
    collections: dict[str, Collection],
    retry: list[tuple[str, str]],
) -> Iterator[Stage]:
    """Project successful promotions up to the next gate, without executing stages."""
    paths = stage_input_paths(video, pipeline)
    collections = collections.copy()
    changing: set[str] = set()
    gate_end: str | None = None
    # A tick can first reach runnable work in the middle of a maker's review
    # chain. Dispatch runs the whole contiguous chain before opening that gate.
    for prior in islice(pipeline.stages, first):
        if pipeline.stages[first].id not in prior.review_chain:
            continue
        try:
            recorded = recorded_gate_review(video, pipeline, state, prior)
        except (ReelError, OSError):
            recorded = None
        if recorded is None or recorded.status != "approved":
            gate_end = prior.review_chain[-1]
        break
    repairs = pending_video_repairs(pipeline, state)
    deferred = deferred_video_repairs(pipeline, state, repairs)
    skipped = deferred.stages if deferred is not None else set()
    unavailable: set[str] = set()

    for index, stage in enumerate(islice(pipeline.stages, first, None), start=first):
        if stage.id in skipped:
            unavailable.update(stage.produces)
            continue
        needs = {*stage.needs, *stage.needs_collections}
        if is_review_stage(stage):
            needs.add("brief")
        if stage.foreach is not None:
            needs.add(stage.foreach.artifact)
        if not needs.isdisjoint(unavailable):
            return
        maker = reviewed_stage(pipeline, index) if is_review_stage(stage) else None
        approved_review = None
        try:
            if maker is not None and changing.isdisjoint(maker.produces):
                approved_review = recorded_gate_review(video, pipeline, state, maker)
            if (
                approved_review is not None
                and approved_review.id == "g3"
                and approved_review.status == "blocked"
            ):
                return
            if index == first:
                runs, approved = True, False
            elif approved_review is not None and approved_review.status == "approved":
                runs, approved = False, True
            else:
                # A projected input may not exist yet. Check all other prerequisites
                # without running a pack's runtime probe or preparing its dependencies.
                ordinary = (paths[name].relative_to(video) for name in needs - changing if name in paths)
                if missing_artifacts(video, ordinary):
                    return
                stage_params(stage, video_params)
                for name in stage.uses:
                    resolve_used_file(pipeline.pack_dir, f"Stage {stage.id!r}", name)
                projected = not changing.isdisjoint(needs)
                runs, approved = _project_stage(
                    video,
                    pipeline,
                    state,
                    stage,
                    index,
                    paths,
                    video_params,
                    collections,
                    max_retries,
                    retry,
                    projected,
                )
                repair = repairs.get(stage.id)
                if repair is not None and (
                    repair.record.repair_stopped
                    or (runs and isinstance(stage, AgentStage) and repair.record.runs >= MAX_RUNS)
                ):
                    return
                if runs and _review_attempt_cap(
                    stage, gate_record(state, maker or stage), reviewer=maker is not None
                ):
                    return
        except (ReelError, OSError):
            # Dispatch owns diagnostics and recovery. This suffix cannot establish reachability.
            return

        if runs:
            yield stage
            changing.update(stage.produces)
        if stage.gate is not None and not approved:
            if not stage.review_chain:
                return
            gate_end = stage.review_chain[-1]
        if stage.id == gate_end:
            return


def _project_stage(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    stage: Stage,
    index: int,
    paths: dict[str, Path],
    video_params: dict[str, VideoParam],
    collections: dict[str, Collection],
    max_retries: int,
    retry: list[tuple[str, str]],
    projected: bool,
) -> tuple[bool, bool]:
    """Return whether the stage could run and whether its gate is already cleared."""
    progress = state.stages[stage.id]
    # Runtime identity is a pack concern, not a preflight tool. For a command
    # with one, leave that part of currency to actual dispatch.
    runtime_sensitive = "runtime_identity.py" in stage.uses
    if stage.foreach is not None and not projected:
        plan = foreach_plan(
            video, pipeline, stage, progress, paths, video_params, probe_runtime=not runtime_sensitive
        )
        target = retry[0][1] if retry and retry[0][0] == stage.id else None
        if target is not None and (
            target not in plan.plans or plan.plans[target].report.status == "complete"
        ):
            raise ReelError("Selected item cannot run.")
        gate = state.gates.get(stage.gate) if stage.gate is not None else None
        runs = False
        for item, work in plan.plans.items():
            decision = plan_item_attempt(
                stage,
                item,
                progress.items.get(item, AttemptState()),
                work,
                max_retries,
                retry=item == target,
                preserve_approved_text=False,
                video_name=video.name,
                compare_attempt_fingerprint=not runtime_sensitive,
            )
            if decision == "exhausted":
                raise ReelError("Item retries exhausted.")
            runs |= decision is not None
        review = foreach_gate(video, stage, gate, plan.hashes, ready=not runs)
        if not runs and (review is None or review.status == "approved"):
            collections.update(plan.collections(video, stage))
        return runs, review is None or review.status == "approved"
    if stage.foreach is not None:
        return True, False

    current = not projected and progress.fingerprint is not None
    same_attempt_inputs = runtime_sensitive and not projected
    if not projected and not runtime_sensitive:
        inputs = stage_inputs(video, pipeline, stage, paths, video_params, collections)
        current = progress.fingerprint == inputs.fingerprint
        same_attempt_inputs = progress.attempt_fingerprint == inputs.fingerprint
    failures = _stage_retry_failures(
        progress, same_inputs=same_attempt_inputs, reviewer=is_review_stage(stage)
    )
    if stage.gate is not None and not projected:
        review = stage_gate_review(video, pipeline, state, index, current=current)
        if review is not None and review.status == "approved":
            return False, True
        if review is not None and review.status == "blocked":
            raise ReelError("Gate blocked.")
        if review is not None and review.status == "missing" and not stage.produces_media:
            failures = 0
    stale = not current or bool(missing_artifacts(video, official_paths(stage).values()))
    if is_review_stage(stage) and progress.status == "complete":
        stale = stale or review_file_changed(video, state, stage)
    action = stage_action(progress, max_retries, stale=stale, failures=failures)
    if action == "exhausted":
        raise ReelError("Stage retries exhausted.")
    return action == "run", False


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
    retry_item: tuple[str, str] | None = None,
) -> str | None:
    # Consume a retry only when its item is authorized to run.
    retry = [retry_item] if retry_item is not None else []
    preflight_done = False

    def before_run(index: int, collections: dict[str, Collection]) -> None:
        nonlocal preflight_done
        if preflight_done:
            return
        preflight_done = True
        agents: dict[str, None] = {}
        media_artifacts = {
            check.definition.artifact
            for check in checks.declarations
            if isinstance(check.definition, BuiltinCheck)
        }
        needs_ffprobe = False
        for stage in _preflight_stages(
            video, pipeline, state, video_params, max_retries, index, collections, retry
        ):
            if isinstance(stage, AgentStage):
                agents[stage.agent] = None
            needs_ffprobe |= not media_artifacts.isdisjoint(stage.produces)
        for agent in agents:
            if message := agent_preflight_warning(agent, root):
                warn(message)
        if needs_ffprobe and which("ffprobe") is None:
            warn("ffprobe is unavailable. Install FFmpeg and put ffprobe on PATH.")

    # Each round is bounded by the cross-review caps, so this loop ends.
    while True:
        try:
            outcome = run_pipeline_pass(
                root,
                video,
                pipeline,
                state,
                video_params,
                max_retries,
                lock_fd,
                checks,
                warn,
                retry=retry,
                before_run=before_run,
            )
        except VideoRepairStoppedError as error:
            if retry:
                stage_id, item = retry[0]
                raise ReelError(
                    f"Cannot retry {stage_id}[{item}]: gate {error.gate!r} is waiting after "
                    "a stopped video repair. Reject the gate, then run reel tick again."
                ) from error
            return error.gate
        if not isinstance(outcome, RoundStarted):
            return outcome


def reviewed_stage(pipeline: ResolvedPipeline, index: int) -> Stage | None:
    """Return the stage the review stage at `index` reviews; it runs just before it."""
    return next(
        (stage for stage in pipeline.stages[:index] if stage.reviewer == pipeline.stages[index].id), None
    )


class VideoRepairStoppedError(Exception):
    def __init__(self, gate: str) -> None:
        self.gate = gate


@dataclass(frozen=True)
class VideoRepair:
    maker: Stage
    record: CrossReviewState
    defects: dict[tuple[str, str | None], list[Defect]]

    def prepare_attempt(
        self,
        stage: Stage,
        video: Path,
        pipeline: ResolvedPipeline,
        state: VideoState,
        *,
        exhausted: bool,
        item: str | None = None,
    ) -> tuple[Defect, ...]:
        defects = tuple(self.defects.get((stage.id, item), ()))
        # Only the saved payload needs authorization. Downstream assembly and
        # extraction legitimately replace the media before the next review.
        reason: Escalation | None = None
        if defects and (
            not repair_media_matches(video, pipeline, self.maker, self.record)
            or not valid_repair_targets(video, pipeline, state, self.maker, defects)
        ):
            reason = "repair_failed"
        elif (isinstance(stage, AgentStage) or exhausted) and self.record.runs >= MAX_RUNS:
            reason = "run_cap"
        elif exhausted:
            reason = "repair_failed"
        if reason is not None and self.maker.gate is not None:
            escalate(video, state, self.maker, reason)
            raise VideoRepairStoppedError(self.maker.gate)
        return defects


def pending_video_repairs(pipeline: ResolvedPipeline, state: VideoState) -> dict[str, VideoRepair]:
    """Locate pending repair batches and their stages up to the reviewer."""
    producers = {name: stage.id for stage in pipeline.stages for name in stage.produces}
    deps = {stage.id: stage_dependencies(stage, producers) for stage in pipeline.stages}
    repairs = {}
    for maker in pipeline.stages:
        if not isinstance(maker.review, list):
            continue
        record = gate_record(state, maker)
        if record is None or not record.pending_defects:
            continue
        by_target: dict[tuple[str, str | None], list[Defect]] = {}
        for defect in record.pending_defects:
            by_target.setdefault(defect.repair_target, []).append(defect)
        target_stages = {name for name, _ in by_target}
        repair = VideoRepair(maker, record, by_target)
        for name in ancestors(maker.id, deps):
            if target_stages.intersection(ancestors(name, deps)):
                repairs[name] = repair
        for name in maker.review_chain[:-1]:
            repairs[name] = repair
    return repairs


@dataclass(frozen=True)
class DeferredRepairs:
    gate: Name
    stages: set[str]


def awaiting_positioning_gate(record: GateState, storyboard_drawing: Stage | None) -> bool:
    if not record.awaiting_positioning_approval:
        return False
    # A drawing repair can archive approval without changing the positioning generation.
    return (
        storyboard_drawing is None
        or not record.approval_history
        or record.approval_history[-1].g1_generation != record.g1_generation
    )


def _storyboard_needs_repair(stage: Stage, pipeline: ResolvedPipeline, record: CrossReviewState) -> bool:
    drawing = storyboard_draw_stage(stage, pipeline.stages)
    return drawing is not None and any(
        defect.repair_target[0] == drawing.id for defect in record.pending_defects or ()
    )


def deferred_video_repairs(
    pipeline: ResolvedPipeline, state: VideoState, repairs: dict[str, VideoRepair] | None = None
) -> DeferredRepairs | None:
    """Keep repairs for later gates from preempting a gate reopened by a G1 switch."""
    for index, stage in enumerate(pipeline.stages):
        if stage.gate is None:
            continue
        gate = state.gates.get(stage.gate)
        drawing = storyboard_draw_stage(stage, pipeline.stages)
        if gate is not None and awaiting_positioning_gate(gate, drawing):
            reopening = index
            gate_id = stage.gate
            break
    else:
        return None
    if repairs is None:
        repairs = pending_video_repairs(pipeline, state)
    if not repairs:
        return None

    later_makers = {stage.id for stage in pipeline.stages[reopening + 1 :]}
    deferred: set[str] = set()
    deferred_outputs: set[str] = set()
    # A reopened storyboard still needs its collection, including a pending drawing repair.
    for stage in pipeline.stages[:reopening]:
        if drawing is not None and stage.id == drawing.id:
            continue
        repair = repairs.get(stage.id)
        if (
            (repair is not None and repair.maker.id in later_makers)
            or not deferred_outputs.isdisjoint(stage.needs)
            or not deferred_outputs.isdisjoint(stage.needs_collections)
            or (stage.foreach is not None and stage.foreach.artifact in deferred_outputs)
        ):
            deferred.add(stage.id)
            deferred_outputs.update(stage.produces)
    return DeferredRepairs(gate_id, deferred) if deferred else None


def reset_video_repair_attempts(pipeline: ResolvedPipeline, state: VideoState, maker: Stage) -> None:
    """Restore retries on the repair path before discarding the pending batch."""
    record = gate_record(state, maker)
    if record is None or not record.pending_defects:
        return
    for stage_id, repair in pending_video_repairs(pipeline, state).items():
        if repair.maker.id != maker.id:
            continue
        progress = state.stages[stage_id]
        active = set(progress.active_items or ())
        attempts = (attempt for item, attempt in progress.items.items() if item in active)
        for attempt in (progress, *attempts):
            if attempt.status in {"failed", "running"}:
                attempt.status = "pending"
                attempt.failures = 0
                attempt.error = None
                attempt.attempt_fingerprint = None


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
    *,
    retry: list[tuple[str, str]],
    before_run: Callable[[int, dict[str, Collection]], None],
) -> str | None | RoundStarted:
    paths = stage_input_paths(video, pipeline)
    collections: dict[str, Collection] = {}
    approved_gates: list[int] = []
    repairs = pending_video_repairs(pipeline, state)
    deferred_repairs = deferred_video_repairs(pipeline, state, repairs)
    if deferred_repairs is not None and retry and retry[0][0] in deferred_repairs.stages:
        stage_id, item = retry[0]
        raise ReelError(
            f"Cannot retry {stage_id}[{item}]: resolve reopened gate {deferred_repairs.gate!r} first."
        )
    for index, stage in enumerate(pipeline.stages):
        if deferred_repairs is not None and stage.id in deferred_repairs.stages:
            continue
        progress = state.stages[stage.id]
        video_repair = repairs.get(stage.id)
        if stage.foreach:
            review, made = run_foreach(
                root,
                video,
                pipeline,
                state,
                stage,
                paths,
                video_params,
                max_retries,
                lock_fd,
                checks,
                warn,
                retry=retry,
                earlier_gates=approved_gates,
                before_run=partial(before_run, index, collections),
                video_repair=video_repair,
            )
            if review is not None and review.status == "waiting":
                return review.id
            if review is not None and review.status == "approved":
                approved_gates.append(index)
            collections.update(made)
            continue
        drawing = storyboard_draw_stage(stage, pipeline.stages)
        if video_repair is not None and video_repair.record.repair_stopped and video_repair.maker.gate:
            if (
                drawing is None
                or (storyboard_gate := state.gates.get(stage.gate or "")) is None
                or not awaiting_positioning_gate(storyboard_gate, drawing)
            ):
                raise VideoRepairStoppedError(video_repair.maker.gate)
            video_repair = None  # Collect the verified drawings for G1, without resuming G3.
        promotion = Promotion(video, stage.id)
        guard = ArtifactGuard(video, stage.id)
        inputs = stage_inputs(video, pipeline, stage, paths, video_params, collections)
        current = progress.fingerprint == inputs.fingerprint
        if current and drawing is not None:
            current = _storyboard_is_current(video, stage, progress)
        # The maker and review stage of a cross-review share the maker's gate cycle.
        maker = reviewed_stage(pipeline, index)
        cycle_stage = maker if maker is not None else (stage if stage.review is not None else None)
        text_review = gate_record(state, stage) if isinstance(stage.review, str) else None
        # A reviewed stage's gate opens after its review, or after repair retries are exhausted.
        review_clear = stage.review is None
        review = stage_gate_review(video, pipeline, state, index, current=current, review_clear=review_clear)
        if review is not None and review.status == "blocked":
            raise ReelError(f"Gate {review.id!r} is blocked. {review.error}")
        if review is not None and not text_repair_failed(stage, text_review):
            if review.status == "missing" and not stage.produces_media:
                progress.status = "pending"
                progress.failures = 0
            if progress.status != "complete":
                hashes = review.artifact_hashes if review.status == "approved" else None
                if (
                    hashes is None
                    and current
                    and video_repair is None
                    and progress.status in {"failed", "running"}
                    and (archived := state.gates.get(review.id)) is not None
                ):
                    hashes = restored_approval_artifacts(
                        video, stage, archived, inputs.fingerprint, progress.artifacts
                    )
                if hashes is not None:
                    # Restoring the producer does not approve a reopened gate.
                    progress.status = "complete"
                    progress.failures = 0
                    progress.error = None
                    progress.attempt_fingerprint = None
                    progress.artifacts = promoted_hashes(stage, hashes)
                    state.save(video)
                    if review.status != "approved" and review_clear:
                        review = stage_gate_review(video, pipeline, state, index, current=current)
        candidate = recorded_gate_review(video, pipeline, state, maker) if maker is not None else None
        if candidate is not None and candidate.id == "g3" and candidate.status == "blocked":
            raise ReelError(f"Gate {candidate.id!r} is blocked. {candidate.error}")
        record = cross_review_record(state, cycle_stage) if cycle_stage is not None else None
        defects: tuple[Defect, ...] = ()
        if (
            video_repair is None
            and isinstance(stage.review, str)
            and record is not None
            and record.round_pending
        ):
            defects = _pending_text_repair(video, pipeline, state, stage, record, paths, current, warn)
        missing = progress.status == "complete" and missing_artifacts(video, official_paths(stage).values())
        attempt_fingerprint = progress.attempt_fingerprint
        # Resetting retries for new inputs must not erase known maker runs
        # before the legacy review count is seeded below.
        maker_failures = progress.failures if maker is None else None
        progress.failures = _stage_retry_failures(
            progress, same_inputs=attempt_fingerprint == inputs.fingerprint, reviewer=maker is not None
        )
        # A review file changed since its promotion no longer matches the gate's revision.
        review_changed = (
            maker is not None and progress.status == "complete" and review_file_changed(video, state, stage)
        )
        action: Literal["skip", "run", "exhausted", "capped"] = stage_action(
            progress, max_retries, stale=not current or bool(missing) or review_changed
        )
        frozen = candidate is not None and candidate.status == "approved"
        if frozen:
            # An approved gate freezes its review: a changed rubric, agent or model
            # does not run the review stage again, and a failed one is not escalated
            # again after the owner accepted it (ADR-0017).
            action = "skip"
        if video_repair is not None and action in {"run", "exhausted"}:
            defects = video_repair.prepare_attempt(
                stage, video, pipeline, state, exhausted=action == "exhausted"
            )
        # A higher retry limit cannot buy another agent run or make a failed repair approvable.
        if action == "exhausted" or (action == "run" and _text_repair_at_cap(stage, text_review)):
            if progress.status == "running":
                progress.status = "failed"
                progress.error = "The previous attempt was interrupted."
                checks.prune()
                state.save(video)
            if maker is None:
                if text_review is not None and text_review.round_pending:
                    # Stop only after the normal fingerprint and retry checks. Also handle repairs
                    # that were already exhausted before repair_failed was saved.
                    if text_review.escalation != "repair_failed":
                        escalate(video, state, stage, "repair_failed")
                        review = stage_gate_review(video, pipeline, state, index, current=current)
                    if review is not None:
                        if review.status == "waiting":
                            return review.id
                        raise ReelError(f"Gate {review.id!r} is {review.status}. {review.error}")
                raise ReelError(f"Stage {stage.id!r} retries exhausted: {progress.error}")
            # A reviewer that keeps failing never passes; the owner decides at the gate.
            escalate_reviewer(video, pipeline, state, maker, "reviewer_failed")
        if (
            record is not None
            and record.reviews is None
            and cycle_stage is not None
            and cycle_stage.gate is not None
            and isinstance(cycle_stage.review, str)
        ):
            # A reopened draft's cached review is provable only until the
            # next edit. Save a confirmed promotion, never an uncertain zero.
            cached = action == "skip" and candidate is not None and not frozen and not record.rounds
            if action == "run" or cached:
                count = _legacy_text_review_count(
                    video,
                    pipeline,
                    state,
                    cycle_stage,
                    state.gates[cycle_stage.gate],
                    record,
                    video_params,
                    maker_failures=maker_failures,
                )
                if action == "run" or count:
                    record.reviews = count
                    if cached:
                        state.save(video)
        if (
            action == "run"
            and video_repair is None
            and record is not None
            and (cap := _review_attempt_cap(stage, record, reviewer=maker is not None)) is not None
        ):
            if maker is not None:
                escalate_reviewer(video, pipeline, state, maker, cap)
                action = "capped"
            elif record.round_pending and current and not missing and progress.artifacts:
                # Failed maker runs promote nothing, so the official outputs are still
                # the ones last reviewed; the review stage reports the run cap.
                progress.status = "complete"
                progress.failures = 0
                progress.error = None
                progress.attempt_fingerprint = None
                record.finish_repair()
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
            review_task = None
            review_media = None
            if video_repair is None and record is not None and maker is not None:
                review_task = _reviewer_run(video, pipeline, state, stage, maker, record, warn)
                record.escalation = None
                if isinstance(maker.review, list):
                    review_media = video_review_media(video, pipeline, maker)
                    if record.reviews is None:
                        record.reviews = 0
            elif video_repair is None and record is not None and not isinstance(stage.review, list):
                if not record.round_pending:
                    record.triggered_by = None
                record.escalation = None
            before_run(index, collections)
            if progress.status == "complete":
                progress.failures = 0
            progress.status = "running"
            progress.error = None
            progress.attempt_fingerprint = inputs.fingerprint
            checks.prune()
            _assign_video_id(state)
            state.save(video)
            gate = state.gates.get(stage.gate) if stage.gate is not None else None
            try:
                promoted = run_stage(
                    root,
                    pipeline.pack_dir,
                    stage,
                    promotion,
                    inputs,
                    guard=guard,
                    guarded=lambda: guarded_artifacts(pipeline, video, recorded_items(state)),
                    state=state,
                    run_budget=video_repair.record if video_repair else record,
                    gate=gate,
                    lock_fd=lock_fd,
                    checks=checks,
                    warn=warn,
                    review_record=recorded_review(state, stage),
                    defects=defects,
                    review_task=review_task,
                    before_promotion=(lambda: verify_earlier_gates(video, pipeline, state, approved_gates))
                    if inputs.collections
                    else None,
                )
            except CommandCleanupError as error:
                _record_command_cleanup_failure(video, state, progress, error)
                raise
            except (ReelError, OSError) as error:
                promotion.recover(committed=False)
                progress.status = "failed"
                if not isinstance(error, StagePrerequisiteError):
                    progress.failures += 1
                progress.error = error.summary if isinstance(error, BlockingCheckError) else str(error)
                exhausted = stage_action(progress, max_retries) == "exhausted"
                if text_review is not None and text_review.round_pending:
                    if exhausted or _text_repair_at_cap(stage, text_review):
                        text_review.escalation = "repair_failed"
                if isinstance(error, OfficialArtifactsChangedError):
                    rerun_changed_media(state, error.changed, stage.id)
                    state.save(video)
                    # Discard only after state records the failure and the media to make again.
                    guard.discard()
                else:
                    state.save(video)
                limit = " — retries exhausted" if exhausted else ""
                raise ReelError(f"Stage {stage.id!r} failed{limit}: {error}") from error
            progress.artifacts = promoted_hashes(stage, promoted)
            if stage.has_diagnostics and gate is not None and gate.approved_revision is not None:
                # Bind recovery to this checked promotion, never to files observed during inspection.
                revision = review_revision(
                    video, stage, gate.review_round, promoted, g1_generation=gate.g1_generation
                )
                if revision == gate.approved_revision:
                    gate.approved_output = approval_output_digest(stage, inputs.fingerprint, promoted)
            progress.status = "complete"
            if video_repair is not None:
                video_repair.record.repair_promoted = True
            progress.failures = 0
            progress.fingerprint = inputs.fingerprint
            progress.attempt_fingerprint = None
            if gate is not None:
                gate.rejection_pending = False
            if record is not None and maker is None and not isinstance(stage.review, list):
                # The rerun a text review asked for is done.
                record.finish_repair()
            elif record is not None and maker is not None:
                if isinstance(maker.review, list):
                    record.media_revision = review_media
                    record.waived_media_revision = None
                    record.finish_repair()
                record.reviews = (record.reviews or 0) + 1
            state.save(video)
            clean_committed_promotion(promotion, warn)
            # An executor can change an earlier official input while this tick holds the lock.
            # Check those approvals again before another stage can consume the changed input.
            if not inputs.collections:
                verify_earlier_gates(video, pipeline, state, approved_gates)
            review = stage_gate_review(video, pipeline, state, index, review_clear=review_clear)
        gate_index = index
        if stage.review is not None:
            # Decided after its review stage, which comes next.
            review = None
        elif maker is not None:
            gate_index = pipeline.stages.index(maker)
            # A frozen review of an approved gate can be stale; it is not acted on.
            reviewer_current = (
                progress.status == "complete"
                and progress.fingerprint == inputs.fingerprint
                and (action == "run" or not review_changed)
                and action != "capped"
            )
            if (
                not frozen
                and reviewer_current
                and record is not None
                and start_round(
                    video,
                    pipeline,
                    state,
                    maker,
                    record,
                    cached_inputs=inputs.paths if action == "skip" else None,
                )
            ):
                return ROUND_STARTED
            settled = frozen or review_settled(
                video,
                pipeline,
                state,
                maker,
                reviewer_current=reviewer_current,
                reviewer_fingerprint=inputs.fingerprint,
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


def _previous_review(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    reviewer: Stage,
    record: CrossReviewState,
    warn: Callable[[str], None],
    *,
    include_unsettled_video: bool = False,
) -> tuple[Review | None, tuple[UnmappedDefect, ...]]:
    """Return reusable findings and, separately, verified history from this cycle."""
    if record.triggered_by is None and not (include_unsettled_video and record.reviews):
        return None, ()
    try:
        review, _ = official_review(video, pipeline.pack_dir, state, reviewer, record.accepted)
    except (ReelError, OSError) as error:
        history: tuple[UnmappedDefect, ...] = ()
        if include_unsettled_video and record.reviews and record.media_revision is not None:
            if isinstance(error, ReviewChangedError):
                path = next(iter(official_paths(reviewer).values()))
                raise ReelError(
                    f"Restore the last promoted video review ({path}) before reviewing again."
                ) from error
            # Rubric changes may retire active findings, not already verified history.
            frozen, _ = official_review(video, pipeline.pack_dir, state, reviewer, frozen=True)
            history = frozen.unmapped
        warn(
            f"The last review by stage {reviewer.id!r} cannot be read with the current rubric, "
            f"so the stage is reviewed afresh: {error}"
        )
        record.triggered_by = None
        return None, history
    return review, review.unmapped


def _pending_text_repair(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    record: CrossReviewState,
    paths: dict[str, Path],
    current: bool,
    warn: Callable[[str], None],
) -> tuple[Defect, ...]:
    """Reconcile a queued text repair before retry exhaustion or the run cap can settle it."""
    reviewer = review_stage_of(pipeline, maker)
    review, _ = _previous_review(video, pipeline, state, reviewer, record, warn)
    dispatch = review is not None
    if review is None:
        # A changed rubric can retire the feedback without cancelling the writer's repair.
        # Recheck the promoted report even on later retries, after the trigger was discarded.
        try:
            review, _ = official_review(
                video, pipeline.pack_dir, state, reviewer, record.accepted, frozen=True
            )
        except (ReelError, OSError):
            review = None
    progress = state.stages[maker.id]
    outputs = official_paths(maker)
    # A changed prompt can require another run without changing the bytes the reviewer saw.
    proven = (
        review is not None
        and outputs.keys() == progress.artifacts.keys()
        and not missing_artifacts(video, outputs.values())
        and all(artifact_hashes(paths[name]).official == progress.artifacts[name] for name in outputs)
    )
    if proven and review is not None and _text_anchors_match(maker, reviewer, paths, review.open_defects):
        blocking = review.blocking
        if blocking:
            return blocking if dispatch else ()

    # Discard the cause and schedule its replacement together, even if the writer is still owed.
    if proven and current and maker.gate is not None and not state.gates[maker.gate].rejection_pending:
        progress.status = "complete"
        progress.failures = 0
        progress.error = None
        progress.attempt_fingerprint = None
    record.finish_repair()
    record.triggered_by = None
    record.escalation = None
    reset_review_attempts(state, maker, rerun=True)
    state.save(video)
    return ()


def _reviewer_run(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    stage: Stage,
    maker: Stage,
    record: CrossReviewState,
    warn: Callable[[str], None],
) -> ReviewerRun:
    if not isinstance(stage, AgentStage):
        raise ReelError(f"Review stage {stage.id!r} must be an agent stage.")
    previous_review, unmapped = _previous_review(
        video,
        pipeline,
        state,
        stage,
        record,
        warn,
        include_unsettled_video=bool(stage.rubric and stage.rubric.targets),
    )
    prior_open = previous_review.open_defects if previous_review is not None else ()
    # A clear review can supply archival evidence but does not start a repair round.
    previous = (
        prior_open
        if previous_review is not None
        and (record.triggered_by is not None or (previous_review.needs_owner and (prior_open or unmapped)))
        else None
    )
    gate = state.gates.get(maker.gate) if maker.gate is not None else None
    note = gate.active_rejection_note() if gate is not None else None
    severities = review_severities(pipeline.pack_dir, stage)
    if not stage.rubric or not stage.rubric.targets:
        reviewed_artifacts = _reviewed_artifacts(maker, stage)
        return ReviewerRun(severities, maker.id, previous, note, reviewed_artifacts=reviewed_artifacts)
    targets = video_targets(state, stage.rubric.targets)
    final_path = video / next(iter(official_paths(maker).values()))
    previous_video = None
    if (
        (prior_open or unmapped)
        and record.media_revision is not None
        and (prior_digest := _promoted_review_digest(state, stage.id)) is not None
    ):
        previous_video = PreviousVideoReview(
            VideoReviewOrigin(review_sha256=prior_digest, media_revision=record.media_revision),
            prior_open,
            unmapped,
        )
    return ReviewerRun(
        severities,
        maker.id,
        previous,
        note,
        targets,
        artifact_hashes(final_path).official,
        previous_video=previous_video,
    )


def escalate(video: Path, state: VideoState, maker: Stage, reason: Escalation | None) -> None:
    record = cross_review_record(state, maker)
    if record.escalation != reason:
        record.escalation = reason
        state.save(video)


def escalate_reviewer(
    video: Path, pipeline: ResolvedPipeline, state: VideoState, maker: Stage, reason: Escalation
) -> None:
    record = cross_review_record(state, maker)
    waived = None
    if isinstance(maker.review, list) and not record.repair_promoted:
        media = video_review_media(video, pipeline, maker)
        if media != record.media_revision:
            waived = media
    if record.escalation != reason or record.waived_media_revision != waived:
        record.waived_media_revision = waived
        record.escalation = reason
        state.save(video)


def _reviewed_artifacts(maker: Stage, reviewer: Stage) -> tuple[str, ...]:
    return tuple(name for name in reviewer.needs if name in maker.produces)


def _text_anchors_match(
    maker: Stage, reviewer: Stage, paths: dict[str, Path], defects: tuple[Defect, ...]
) -> bool:
    texts = artifact_texts(paths[name] for name in _reviewed_artifacts(maker, reviewer))
    normalized = [normalize_whitespace(text) for text in texts]
    return all(text_anchor_matches(defect, normalized) for defect in defects)


def start_round(
    video: Path,
    pipeline: ResolvedPipeline,
    state: VideoState,
    maker: Stage,
    record: CrossReviewState,
    *,
    cached_inputs: dict[str, Path] | None,
) -> bool:
    """Act on a current review: send blocking defects back to the maker or settle the gate.

    The decision depends only on recorded state and the official review, and a
    round is recorded with the maker's reset in one save, so a tick interrupted
    on either side of that save neither skips nor repeats a round.
    """
    reviewer = review_stage_of(pipeline, maker)
    review, _ = official_review(video, pipeline.pack_dir, state, reviewer, record.accepted)
    if (
        cached_inputs is not None
        and not review.video
        and review.open_defects
        and not _text_anchors_match(maker, reviewer, cached_inputs, review.open_defects)
    ):
        record.triggered_by = None
        reset_review_attempts(state, maker, rerun=True)
        state.save(video)
        return True
    decision = decide_review(record, review, runs_per_round(pipeline, review))
    if decision == "clear" and record.triggered_by is not None:
        # A settled review ends the run of rounds; the next review starts afresh.
        record.triggered_by = None
        record.escalation = None
        state.save(video)
    if decision != "rerun":
        if isinstance(maker.review, list) and record.round_pending:
            record.finish_repair()
            state.save(video)
        escalate(video, state, maker, None if decision == "clear" else decision)
        return False
    record.rounds += 1
    record.triggered_by = review.verdict_key
    record.round_pending = True
    if isinstance(maker.review, list):
        record.pending_defects = review.blocking
    record.escalation = None
    targets = {defect.repair_target for defect in review.blocking} if review.video else {(maker.id, None)}
    if review.video:
        drawing_stages = {name for name, _ in targets}
        for stage in pipeline.stages:
            if stage.id == maker.id:
                break
            drawing = storyboard_draw_stage(stage, pipeline.stages)
            if drawing is not None and drawing.id in drawing_stages and stage.gate is not None:
                gate = state.gates[stage.gate]
                gate.archive_approval()
                gate.review_round += 1
                gate.error = gate.error_revision = None
    for target in targets:
        attempt = repair_attempt(state, target)
        attempt.status = "pending"
        attempt.failures = 0
        attempt.error = None
    state.save(video)
    return True


def _record_command_cleanup_failure(
    video: Path, state: VideoState, attempt: AttemptState, error: CommandCleanupError
) -> None:
    # Only the state may change while the previous command can still be using staging.
    attempt.status = "failed"
    attempt.failures += 1
    attempt.error = str(error)
    try:
        state.save(video)
    except (ReelError, OSError) as save_error:
        raise CommandCleanupError(
            f"{error} Could not record the failed attempt: {save_error}"
        ) from save_error


@contextmanager
def _command_scratch(staging: Path) -> Iterator[Path]:
    scratch = Path(mkdtemp(prefix="command-", dir=staging))
    retain = False
    try:
        yield scratch
    except CommandCleanupError:
        retain = True
        raise
    finally:
        if not retain:
            discard_artifacts(scratch)


def _command_log_tail(log: TextIO) -> str:
    fd = log.fileno()
    limit = 4 * 1000  # At most four UTF-8 bytes per character.
    offset = max(0, fstat(fd).st_size - limit)
    return pread(fd, limit, offset).decode("utf-8", errors="replace").strip()[-1000:]


def log_tail(log: TextIO, extra: str = "") -> str:
    """Return the end of a stage log, with extra detail, as a suffix for an error message."""
    log.flush()
    log.seek(0)
    output = "\n".join(filter(None, (log.read().strip()[-1000:], extra)))
    return f": {output}" if output else ""


def clean_committed_promotion(promotion: Promotion, warn: Callable[[str], None]) -> None:
    try:
        promotion.recover(committed=True)
    except OSError as error:
        item = f"[{promotion.item}]" if promotion.item is not None else ""
        warn(f"Could not clean up promotion for {promotion.stage_id}{item}: {error}")


def recheck_collections(video: Path, collections: dict[str, Collection]) -> None:
    checked: set[Path] = set()
    for collection in collections.values():
        collection.recheck(video, check_source=collection.source not in checked)
        checked.add(collection.source)


def run_stage(
    root: Path,
    pack_dir: Path,
    stage: Stage,
    promotion: Promotion,
    inputs: StageInputs,
    *,
    guard: ArtifactGuard,
    # Listing the guarded artifacts walks every item, so only an agent run asks for it.
    guarded: Callable[[], tuple[GuardedArtifact, ...]],
    state: VideoState,
    run_budget: CrossReviewState | None,
    gate: GateState | None,
    lock_fd: int,
    checks: StageChecks,
    warn: Callable[[str], None],
    review_record: ReviewRecord | None = None,
    defects: tuple[Defect, ...] = (),
    review_task: ReviewerRun | None = None,
    before_promotion: Callable[[], None] | None = None,
) -> dict[str, ArtifactHashes]:
    """Run a stage in staging and promote its outputs once they pass checks.

    `defects` are the blocking defects a review sends back to this stage, and
    `review_task` is set when the stage is a review stage.
    """
    video = promotion.video
    recheck_collections(video, inputs.collections)
    evidence = None
    if review_task is not None and review_task.final_digest is not None:
        evidence = Evidence.read(inputs.paths[stage.needs[0]])
        if evidence.final_sha256 != review_task.final_digest:
            raise ReelError("Video review evidence does not match the final media.")
    staging = video / ".staging"
    scratch_directory = (
        TemporaryDirectory(prefix=f"{stage.id}-", dir=staging)
        if isinstance(stage, AgentStage)
        else _command_scratch(staging)
    )
    with scratch_directory as directory:
        scratch = Path(directory)
        work = scratch / "work"
        work.mkdir()
        item_path = None
        if inputs.item is not None:
            item_path = scratch / "item.json"
            item_path.write_text(inputs.item.model_dump_json(), encoding="utf-8")
        manifest_paths = {}
        for name, collection in inputs.collections.items():
            manifest_path = scratch / f"collection-{name}.json"
            collection.write(manifest_path)
            manifest_paths[name] = str(manifest_path)
        # A background process can inherit stdout after the stage command exits.
        # Log to a file so checking the result does not wait for it to close a pipe.
        with TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
            blocker_error = ""
            if isinstance(stage, AgentStage):
                if state.g1_revision is None:
                    raise StagePrerequisiteError(
                        "This video has no pinned G1 revision. Start a video with an approved G1."
                    )
                try:
                    identity = read_approved_positioning(root, state.g1_revision)
                except (ReelError, OSError) as error:
                    raise StagePrerequisiteError(str(error)) from error
                dependency_paths = prepare_dependencies(root, pack_dir, inputs.dependencies)
                previous = None
                reviewed = None
                previous_dir = scratch / "previous"
                previous_paths = {
                    name: previous_dir / artifact.path for name, artifact in stage.produces.items()
                }
                if promotion.item is not None and gate is not None:
                    # Only an item the owner rejected gets its gate (ADR-0013 per item).
                    note = snapshot_rejected_item(stage, promotion, gate, previous_dir)
                    previous = RejectedOutput(note, previous_paths)
                elif gate is not None and gate.rejection_pending and gate.last_rejection is not None:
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
                    review_note = gate.active_rejection_note() if gate is not None else None
                    reviewed = ReviewedOutput(defects_json(defects), previous_paths, review_note)
                artifact_paths, used_files = inputs.paths, inputs.used_files
                task = None
                if review_task is not None:
                    # A reviewer reads copies in its own scratch directory, never the maker's log.
                    copies = copy_reviewer_inputs(
                        scratch,
                        artifact_paths,
                        used_files,
                        video=video,
                        pack_dir=pack_dir.resolve(),
                        inline=stage.agent == "omp",
                        read_only=tuple(stage.needs) if evidence else (),
                    )
                    artifact_paths, used_files = copies.artifacts, copies.used_files
                    if copies.inline_files is not None:
                        copied_fingerprint, _ = stage_fingerprint(
                            stage,
                            artifact_paths,
                            inputs.params,
                            used_files,
                            inputs.prompt,
                            inputs.dependencies,
                            pack_dir=pack_dir,
                        )
                        if copied_fingerprint != inputs.fingerprint:
                            raise ReelError("Review evidence changed while staging. Run tick again.")
                    previous_defects: Path | list[dict[str, str]] | None = None
                    if review_task.previous is not None:
                        if copies.inline_files is not None:
                            previous_defects = [defect.as_json() for defect in review_task.previous]
                        else:
                            previous_defects = scratch / "previous-defects.json"
                            previous_defects.write_text(defects_json(review_task.previous), encoding="utf-8")
                    task = ReviewTask(
                        review_task.target,
                        previous_defects,
                        review_task.owner_note,
                        review_task.video_targets,
                        visual_meaning=bool(evidence and evidence.visual_checks),
                        reviewed_artifacts=review_task.reviewed_artifacts,
                        inline_files=copies.inline_files,
                    )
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
                    item=item_path,
                    collections=manifest_paths,
                    dependencies=dependency_paths,
                )
                adapter = AGENT_ADAPTERS[stage.agent]
                # The prompt names official artifacts by absolute path and Codex runs
                # without a sandbox, so verify them afterwards instead of trusting the
                # prompt. Command stages are pack code trusted like the harness
                # (ADR-0002), and hashing every artifact, media included, before each
                # render would slow Long videos, so only agent stages are guarded.
                snapshot = guard.capture(guarded())
                try:
                    images = evidence.images(artifact_paths[stage.needs[0]]) if evidence is not None else None
                    if run_budget is not None:
                        # Persist before dispatch so an interrupted adapter run still counts.
                        run_budget.runs += 1
                        state.save(video)
                    try:
                        if images is not None:
                            exit_code = adapter.run(stage.model, prompt, work, log, lock_fd, images=images)
                        else:
                            exit_code = adapter.run(stage.model, prompt, work, log, lock_fd)
                    except StagePrerequisiteError:
                        # The adapter confirmed that it did not launch the agent.
                        if run_budget is not None:
                            run_budget.runs -= 1
                            try:
                                state.save(video)
                            except OSError:
                                # Keep the prerequisite error so the caller skips charging a retry.
                                # Its failure-state save also persists the refund or reports the write error.
                                pass
                        raise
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
                dependency_paths = prepare_dependencies(root, pack_dir, inputs.dependencies)
                context = {
                    "REEL_COLLECTIONS": dumps(manifest_paths),
                    "REEL_DEPENDENCIES": dumps({name: str(path) for name, path in dependency_paths.items()}),
                    "REEL_ITEM": str(item_path) if item_path is not None else "",
                    "REEL_REJECTION_NOTE_FILE": "",
                }
                command_note = None
                if promotion.item is not None and gate is not None and gate.last_rejection is not None:
                    command_note = gate.last_rejection.note
                elif gate is not None and isinstance(stage.review, str):
                    if gate.rejection_pending or (gate.cross_review and gate.cross_review.round_pending):
                        command_note = gate.active_rejection_note()
                if command_note is not None:
                    note_path = scratch / "rejection-note.txt"
                    note_path.write_text(command_note, encoding="utf-8")
                    context["REEL_REJECTION_NOTE_FILE"] = str(note_path)
                env = {
                    **environ,
                    **context,
                    IN_STAGE_ENV: "1",
                    "REEL_BRIEF": str(video / "brief.md"),
                    "REEL_INPUTS": dumps({name: str(path) for name, path in inputs.paths.items()}),
                    "REEL_PARAMS": dumps(inputs.params, sort_keys=True, allow_nan=False),
                    "REEL_STAGING": str(work),
                }
                env.pop("REEL_RUNTIME_IDENTITY", None)
                if inputs.runtime_identity is not None:
                    env["REEL_RUNTIME_IDENTITY"] = inputs.runtime_identity.decode("ascii")
                env.pop(REVIEW_DEFECTS_ENV, None)
                if defects:
                    # Commands do not read prompts, so defects arrive as a file (ADR-0017).
                    defects_file = scratch / "review-defects.json"
                    defects_file.write_text(defects_json(defects), encoding="utf-8")
                    env[REVIEW_DEFECTS_ENV] = str(defects_file)
                try:
                    exit_code = run_command_process(
                        stage.command,
                        cwd=pack_dir,
                        env=env,
                        log=log,
                        lock_fd=lock_fd,
                        timeout=COMMAND_TIMEOUT_SECONDS,
                        scratch=scratch,
                    )
                except CommandCleanupError as error:
                    try:
                        tail = _command_log_tail(log)
                    except OSError:
                        raise error from None
                    if tail:
                        raise CommandCleanupError(f"{error} Log tail: {tail}") from error
                    raise
                except TimeoutExpired as error:
                    tail = _command_log_tail(log)
                    detail = f": {tail}" if tail else ""
                    raise ReelError(
                        f"Command timed out after {COMMAND_TIMEOUT_SECONDS:g} seconds.{detail}"
                    ) from error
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
            review = validate_review(
                review,
                target=review_task.target,
                artifact_texts=artifact_texts(inputs.paths[name] for name in review_task.reviewed_artifacts),
                previous=review_task.previous,
                evidence=evidence,
                video_targets=review_task.video_targets,
                previous_video=review_task.previous_video,
                required_items=review_task.severities.required,
            )
            # Freeze the effective severities and evidence, not the later pack files.
            review_path.write_bytes(freeze_review(contents, review))
        hashes = inspect_artifacts(candidate, stage.produces)

        checks.run(stage, candidate, hashes, lock_fd, warn)
        recheck_collections(video, inputs.collections)
        if before_promotion is not None:
            before_promotion()
        promotion.install(candidate)
        return hashes
