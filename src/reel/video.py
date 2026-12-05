from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
from hashlib import file_digest, sha256
from json import dumps
from os import environ
from pathlib import Path
from shutil import copyfile, rmtree
from subprocess import DEVNULL, STDOUT, run
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Literal, Self

from pydantic import Field, ValidationError

from reel.channel import G1Revision, Name, ReelError, validate_name
from reel.pipeline import ChannelSettings, Config, ResolvedPipeline, Stage, StrictModel, load_pipeline
from reel.positioning import IN_STAGE_ENV, active_g1_revision
from reel.storage import write_atomically


class VideoSettings(Config):
    pipeline: str


class StageState(StrictModel):
    status: Literal["pending", "running", "failed", "complete"] = "pending"
    failures: int = Field(default=0, ge=0)
    error: str | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)


class VideoState(StrictModel):
    schema_version: Literal[1]
    g1_revision: G1Revision | None = None
    stages: dict[Name, StageState]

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
        exclude = {"g1_revision"} if self.g1_revision is None else None
        contents = self.model_dump_json(indent=2, exclude=exclude) + "\n"
        write_atomically(video / "state.json", contents.encode("utf-8"), staging=staging)


def stage_action(progress: StageState, max_retries: int) -> Literal["skip", "run", "exhausted"]:
    if progress.status == "complete":
        return "skip"
    if progress.failures > max_retries:
        return "exhausted"
    return "run"


def video_path(root: Path, name: str) -> Path:
    validate_name(name, "video")
    return root / "videos" / name


def new_video(root: Path, name: str, pipeline: str, brief: Path) -> None:
    ChannelSettings.read(root / "channel.yaml")
    revision = active_g1_revision(root)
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
        (draft / ".gitignore").write_text("/.staging/\n", encoding="utf-8")
        VideoState(
            schema_version=1,
            g1_revision=revision,
            stages={stage.id: StageState() for stage in resolved.stages},
        ).save(draft)
        draft.rename(video)


def find_video(root: Path, name: str) -> Path:
    video = video_path(root, name)
    if not video.is_dir():
        raise ReelError(f"Unknown video {name!r}.")
    return video


def video_status(root: Path, name: str) -> dict[str, StageState]:
    return VideoState.load(find_video(root, name)).stages


def tick_video(root: Path, name: str) -> None:
    video = find_video(root, name)
    staging = video / ".staging"
    staging.mkdir(exist_ok=True)
    with (staging / "tick.lock").open("a") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError as error:
            raise ReelError(f"Video {name!r} is already running.") from error
        settings = ChannelSettings.read(root / "channel.yaml")
        pipeline = load_pipeline(root, VideoSettings.read(video / "video.yaml").pipeline)
        interrupted = False
        try:
            run_pipeline(video, pipeline, settings.max_retries, lock.fileno())
        except KeyboardInterrupt:
            interrupted = True
            raise
        finally:
            # Release inherited copies after the stage commands have exited. On interruption,
            # a command may still be using staging, so let it release the lock on exit.
            if not interrupted:
                flock(lock, LOCK_UN)


def run_pipeline(video: Path, pipeline: ResolvedPipeline, max_retries: int, lock_fd: int) -> None:
    state = VideoState.load(video)
    if set(state.stages) != {stage.id for stage in pipeline.stages}:
        raise ReelError("The pipeline's stages do not match this video's recorded state.")

    inputs = {"brief": video / "brief.md"}
    for stage in pipeline.stages:
        progress = state.stages[stage.id]
        destination = video / "artifacts" / stage.id
        action = stage_action(progress, max_retries)
        if progress.status == "running" and destination.exists():
            # An interrupted attempt may have promoted its artifacts before saving state.
            rmtree(destination)
        if action == "exhausted":
            if progress.status == "running":
                progress.status = "failed"
                progress.error = "The previous attempt was interrupted."
                state.save(video)
            raise ReelError(f"Stage {stage.id!r} retries exhausted: {progress.error}")
        if action == "run":
            progress.status = "running"
            progress.error = None
            state.save(video)
            try:
                progress.artifacts = run_stage(
                    pipeline.pack_dir,
                    stage,
                    destination,
                    video,
                    {name: str(inputs[name]) for name in stage.needs},
                    lock_fd=lock_fd,
                )
            except (ReelError, OSError) as error:
                progress.status = "failed"
                progress.failures += 1
                progress.error = str(error)
                state.save(video)
                limit = " — retries exhausted" if stage_action(progress, max_retries) == "exhausted" else ""
                raise ReelError(f"Stage {stage.id!r} failed{limit}: {error}") from error
            progress.status = "complete"
            state.save(video)
        inputs.update({name: destination / artifact.path for name, artifact in stage.produces.items()})


def run_stage(
    pack_dir: Path, stage: Stage, destination: Path, video: Path, inputs: dict[str, str], *, lock_fd: int
) -> dict[str, str]:
    with TemporaryDirectory(prefix=f"{stage.id}-", dir=video / ".staging") as directory:
        scratch = Path(directory)
        work = scratch / "work"
        work.mkdir()
        resolved_work = work.resolve()
        # A background process can inherit stdout after the stage command exits.
        # Log to a file so checking the result does not wait for it to close a pipe.
        with TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
            result = run(
                stage.command,
                cwd=pack_dir,
                env={
                    **environ,
                    IN_STAGE_ENV: "1",
                    "REEL_BRIEF": str(video / "brief.md"),
                    "REEL_INPUTS": dumps(inputs),
                    "REEL_STAGING": str(work),
                },
                stdin=DEVNULL,
                stdout=log,
                stderr=STDOUT,
                # Keep the video locked if the CLI exits while this command is still running.
                pass_fds=(lock_fd,),
                check=False,
            )
            if result.returncode:
                log.seek(0)
                output = log.read().strip()[-1000:]
                detail = f": {output}" if output else ""
                raise ReelError(f"Command exited with status {result.returncode}{detail}")

        promotion = scratch / "promotion"
        promotion.mkdir()
        hashes: dict[str, str] = {}
        for name, artifact in stage.produces.items():
            staged = work / artifact.path
            if not staged.exists():
                raise ReelError(f"Missing artifact {name!r}: {artifact.path}")
            if staged.resolve() != resolved_work / artifact.path:
                raise ReelError(f"Staged artifact {name!r} must not use a symbolic link.")
            hashes[name] = artifact_hash(staged)
            target = promotion / artifact.path
            target.parent.mkdir(parents=True, exist_ok=True)
            staged.rename(target)

        destination.parent.mkdir(exist_ok=True)
        promotion.rename(destination)
        return hashes


def artifact_hash(path: Path) -> str:
    if path.is_symlink():
        raise ReelError(f"Staged artifact contains a symbolic link: {path.name}")
    if path.is_file():
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest()
    if not path.is_dir():
        raise ReelError(f"Staged artifact must be a regular file or directory: {path.name}")
    manifest = [(child.name, artifact_hash(child)) for child in sorted(path.iterdir())]
    return sha256(dumps(manifest).encode("utf-8")).hexdigest()
