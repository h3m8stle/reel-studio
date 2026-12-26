"""Verified, append-only upgrades of completed v1 videos to foreach state."""

from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory

from reel.artifacts import Promotion, inspect_artifacts, official_paths, promoted_hashes, require_no_symlink
from reel.channel import ReelError, channel_path, independent_file
from reel.integrity import ArtifactGuard
from reel.pipeline import ResolvedPipeline, Stage, check_channel, load_pipeline
from reel.positioning import read_approved_positioning
from reel.stage_environment import require_outside_stage
from reel.storage import write_atomically
from reel.video import (
    StageState,
    VideoSettings,
    VideoState,
    find_video,
    inspect_pipeline,
    lock_video,
    media_ignore_rules,
    shared_packs_lock,
    stage_input_paths,
    stage_inputs,
    video_pipeline,
)


@dataclass(frozen=True)
class UpgradeFiles:
    state: bytes
    ignore: bytes

    @classmethod
    def read(cls, directory: Path) -> "UpgradeFiles":
        return cls(
            independent_file(directory / "state.json", "Video state").read_bytes(),
            independent_file(directory / ".gitignore", "Video ignore file").read_bytes(),
        )


def verify_completed_prefix(
    video: Path, pipeline: ResolvedPipeline, settings: VideoSettings, state: VideoState
) -> None:
    if tuple(stage.id for stage in pipeline.stages) != tuple(state.stages):
        raise ReelError("The pipeline must retain the existing stages in their original order.")
    paths = stage_input_paths(video, pipeline)
    for stage in pipeline.stages:
        progress = state.stages[stage.id]
        if progress.status != "complete" or progress.error is not None:
            raise ReelError(f"Stage {stage.id!r} is not cleanly complete.")
        for journal in (Promotion(video, stage.id).journal, ArtifactGuard(video, stage.id).journal):
            if journal.exists() or journal.is_symlink():
                raise ReelError(f"Stage {stage.id!r} has unfinished recovery; restore the old pipeline.")
        inputs = stage_inputs(video, pipeline, stage, paths, settings.params, {})
        if inputs.fingerprint != progress.fingerprint:
            raise ReelError(f"Stage {stage.id!r} is stale; restore its original pipeline and inputs.")
        for name, path in official_paths(stage).items():
            require_no_symlink(video, path)
            if not (video / path).exists():
                raise ReelError(f"Stage {stage.id!r} is missing artifact {name!r}.")
        hashes = inspect_artifacts(Promotion(video, stage.id).destination, stage.produces)
        if promoted_hashes(stage, hashes) != progress.artifacts:
            raise ReelError(f"Stage {stage.id!r} has changed artifact hashes.")
    reviews = inspect_pipeline(video, pipeline, state, settings.params).gates
    if {review.id for review in reviews} != state.gates.keys():
        raise ReelError("The existing pipeline gates do not match the recorded gates.")
    for review in reviews:
        gate = state.gates[review.id]
        if review.status != "approved" or review.revision != gate.approved_revision or gate.rejection_pending:
            raise ReelError(f"Gate {review.id!r} does not have a current approval.")


def require_unused_stages(video: Path, stages: tuple[str, ...]) -> None:
    for stage in stages:
        path = Path("artifacts", stage)
        require_no_symlink(video, path)
        if (video / path).exists():
            raise ReelError(f"Stage {stage!r} already has artifacts; restore from the pre-upgrade snapshot.")


def upgraded_files(root: Path, video: Path, settings: VideoSettings, original: UpgradeFiles) -> UpgradeFiles:
    old = VideoState.parse(original.state, video / "state.json")
    if old.schema_version != 1 or not old.stages or old.g1_revision is None:
        raise ReelError("Upgrade requires a v1 video with recorded stages and a pinned G1 revision.")
    read_approved_positioning(root, old.g1_revision)
    check_channel(root)
    pipeline = load_pipeline(root, settings.pipeline)
    prefix = pipeline.stages[: len(old.stages)]
    added = pipeline.stages[len(old.stages) :]
    if any(stage.foreach for stage in prefix):
        raise ReelError("Upgrade must retain the existing non-foreach stages as the pipeline prefix.")
    if not any(stage.foreach for stage in added):
        raise ReelError("Upgrade requires an appended foreach stage.")
    verify_completed_prefix(video, replace(pipeline, stages=prefix), settings, old)
    require_unused_stages(video, tuple(stage.id for stage in added))
    old.schema_version = 2
    old.stages.update({stage.id: StageState(active_items=[] if stage.foreach else None) for stage in added})
    return UpgradeFiles(old.contents(), append_media_rules(original.ignore, added))


def append_media_rules(contents: bytes, stages: tuple[Stage, ...]) -> bytes:
    rules = [rule.encode("utf-8") for rule in media_ignore_rules(stages)]
    if not rules:
        return contents
    # Append even if an identical rule appeared earlier: a later negation must not unignore media.
    separator = b"\n" if contents and not contents.endswith(b"\n") else b""
    return contents + separator + b"\n".join(rules) + b"\n"


def ensure_backup_ignored(video: Path, backup: Path) -> None:
    # Query Git's actual rules and index, not just the contents of the video's .gitignore.
    paths = [backup.parent.relative_to(video).as_posix() + "/"]
    paths += [
        (backup / version / filename).relative_to(video).as_posix()
        for version in ("original", "upgraded")
        for filename in ("state.json", ".gitignore")
    ]
    encoded_paths = [path.encode() for path in paths]
    result = run(
        ["git", "check-ignore", "-z", "--stdin"],
        input=b"\0".join(encoded_paths) + b"\0",
        cwd=video,
        shell=False,
        capture_output=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.decode(errors="replace").strip()
        raise ReelError(f"Could not verify Git ignore rules for the upgrade backup: {detail}")
    ignored = set(result.stdout.split(b"\0"))
    if not ignored.issuperset(encoded_paths):
        raise ReelError("Git must ignore .staging/ and its upgrade backup files before upgrading.")


def save_backup(backup: Path, original: UpgradeFiles, upgraded: UpgradeFiles) -> None:
    with TemporaryDirectory(dir=backup.parent) as scratch:
        draft = Path(scratch) / "backup"
        draft.mkdir(mode=0o700)
        for name, files in (("original", original), ("upgraded", upgraded)):
            directory = draft / name
            directory.mkdir()
            write_atomically(directory / "state.json", files.state)
            write_atomically(directory / ".gitignore", files.ignore)
        draft.rename(backup)


def promote_upgrade(video: Path, current: UpgradeFiles, source: UpgradeFiles, target: UpgradeFiles) -> None:
    ignore = video / ".gitignore"
    state = video / "state.json"
    staging = video / ".staging"
    try:
        if current.ignore != target.ignore:
            write_atomically(ignore, target.ignore, staging=staging)
        if current.state != target.state:
            write_atomically(state, target.state, staging=staging)
    except (OSError, KeyboardInterrupt):
        # After an interrupted attempt, the live ignore file may already contain
        # the target rules. Restore the saved rules matching the state that remains.
        if state.read_bytes() == source.state and ignore.read_bytes() != source.ignore:
            write_atomically(ignore, source.ignore, staging=staging)
        raise


def upgrade_video(root: Path, name: str, *, rollback: bool) -> None:
    require_outside_stage("Cannot upgrade or roll back a video")
    video = channel_path(root, find_video(root, name))
    with shared_packs_lock(root), lock_video(video):
        settings = VideoSettings.read(independent_file(video / "video.yaml", "Video settings"))
        current = UpgradeFiles.read(video)
        backup = video / ".staging" / "v1-upgrade"
        if backup.exists() or backup.is_symlink():
            for entry in ("original", "upgraded"):
                require_no_symlink(video, (backup / entry).relative_to(video))
            original = UpgradeFiles.read(backup / "original")
            upgraded = UpgradeFiles.read(backup / "upgraded")
            if current.state not in (original.state, upgraded.state) or current.ignore not in (
                original.ignore,
                upgraded.ignore,
            ):
                raise ReelError("The video changed after upgrade preparation; use the pre-upgrade snapshot.")
        else:
            original = current
            upgraded = None

        if rollback:
            if upgraded is None:
                raise ReelError("No upgrade backup exists for this video.")
            old = VideoState.parse(original.state, backup / "original" / "state.json")
            new = VideoState.parse(upgraded.state, backup / "upgraded" / "state.json")
            require_unused_stages(video, tuple(new.stages.keys() - old.stages.keys()))
            try:
                pipeline = video_pipeline(root, settings, old, validate_checks=True)
            except ReelError as error:
                raise ReelError(f"Restore the original pack before rolling back: {error}") from error
            verify_completed_prefix(video, pipeline, settings, old)
            promote_upgrade(video, current, upgraded, original)
            with TemporaryDirectory(dir=backup.parent) as scratch:
                backup.rename(Path(scratch) / "finished")
        else:
            target = upgraded_files(root, video, settings, original)
            if upgraded is None:
                ensure_backup_ignored(video, backup)
                save_backup(backup, original, target)
            elif upgraded != target:
                raise ReelError("The pending upgrade differs from this pipeline; roll back before retrying.")
            promote_upgrade(video, current, original, target)
