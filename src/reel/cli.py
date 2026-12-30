from pathlib import Path
from typing import Literal

import click
from click.core import Context

from reel import __version__
from reel.channel import ReelError, find_channel, init_channel
from reel.cross_review import describe_cross_review
from reel.gates import GateReview, gate_text_artifacts
from reel.pack import add_pack, check_installed_pack_digests, update_pack
from reel.pipeline import check_channel
from reel.playback import PlaybackResult
from reel.positioning import read_active_g1_revision, read_g1_draft
from reel.upgrade import upgrade_video
from reel.video import (
    apply_channel_g1,
    boundary_review_status,
    decide_gate,
    handoff_video,
    new_video,
    record_gate_playback,
    review_boundary_videos,
    show_gate,
    switch_video_g1,
    tick_video,
    video_status,
)


class ReelGroup(click.Group):
    def invoke(self, ctx: Context) -> object:
        try:
            return super().invoke(ctx)
        except (ReelError, OSError) as error:
            raise click.ClickException(str(error)) from error


@click.group(cls=ReelGroup)
@click.version_option(__version__, prog_name="reel")
def main() -> None:
    """Orchestrate AI video production for a channel."""


@main.command("init")
@click.argument("directory", type=click.Path(path_type=Path, file_okay=False), default=".")
@click.option("--pack", help="Copy this pack from the kit.")
def init(directory: Path, pack: str | None) -> None:
    """Initialize a channel in an empty directory."""
    init_channel(directory, pack)
    click.echo(f"Initialized channel in {directory.resolve()}")


@main.group()
def g1() -> None:
    """Review and approve channel positioning."""


@g1.command("show")
def show_g1() -> None:
    """Show the draft and the exact revision to submit for approval."""
    root = find_channel()
    draft = read_g1_draft(root)
    active = read_active_g1_revision(root)
    contents = draft.contents.decode("utf-8")
    click.echo(contents, nl=not contents.endswith("\n"))
    click.echo(f"G1 revision: {draft.revision}")
    click.echo(f"Active revision: {active or 'none'}")


@g1.command("approve")
@click.argument("revision")
@click.option("--by", "owner", required=True, help="Name of the channel owner approving this revision.")
@click.option("--tightens-boundary-from", help="Confirm a tightening against this active G1 revision.")
def approve_positioning(revision: str, owner: str, tightens_boundary_from: str | None) -> None:
    """Approve the reviewed revision and apply it to new videos."""
    review = apply_channel_g1(find_channel(), revision, owner, tightens_from=tightens_boundary_from)
    click.echo(f"Approved and applied G1 revision {revision}.")
    if review is not None:
        click.echo(f"Boundary review {review.id}: {len(review.videos)} videos. Run reel g1 review.")
        for name in review.videos.values():
            click.echo(f"{name}: pending")


@g1.command("switch")
@click.argument("video")
@click.argument("revision")
@click.option("--return-to", help="Affected gate; defaults to the first gate before any approval.")
@click.option("--review", "review_id", help="Resolve a hold in this G1 boundary review.")
def switch_positioning(video: str, revision: str, return_to: str | None, review_id: str | None) -> None:
    """Switch one video to another approved G1 revision."""
    gate = switch_video_g1(find_channel(), video, revision, return_to, review_id=review_id)
    if gate is None:
        click.echo(f"Video {video!r} already uses G1 revision {revision}.")
    else:
        click.echo(f"Switched {video!r} to G1 revision {revision}; returning to gate {gate!r}.")


@g1.group("review", invoke_without_command=True)
@click.pass_context
def g1_review(ctx: Context) -> None:
    """Show or decide the current tightening review."""
    if ctx.invoked_subcommand is not None:
        return
    review, videos = boundary_review_status(find_channel())
    if review is None:
        click.echo("No G1 boundary review.")
        return
    click.echo(f"Boundary review: {review.id}")
    click.echo(f"Tightening target: {review.target}")
    for name, status in videos:
        click.echo(f"{name}: {status}")


def _review_videos(review: str, videos: tuple[str, ...], *, hold: bool) -> None:
    decision: Literal["held", "continued"] = "held" if hold else "continued"
    failed = False
    for name, error in review_boundary_videos(find_channel(), review, videos, decision):
        if error is not None:
            show_warning(error)
            failed = True
        else:
            click.echo(f"{name}: {decision}")
    if failed:
        raise ReelError("Some boundary review decisions could not be recorded.")


@g1_review.command("continue")
@click.argument("review")
@click.argument("videos", nargs=-1, required=True)
def continue_boundary(review: str, videos: tuple[str, ...]) -> None:
    """Clear unaffected videos without changing their pinned G1."""
    _review_videos(review, videos, hold=False)


@g1_review.command("hold")
@click.argument("review")
@click.argument("videos", nargs=-1, required=True)
def hold_boundary(review: str, videos: tuple[str, ...]) -> None:
    """Keep affected videos blocked until they adopt the tightening."""
    _review_videos(review, videos, hold=True)


@main.group()
def pack() -> None:
    """Install and update channel copies of kit packs."""


@pack.command("add")
@click.argument("name")
def pack_add(name: str) -> None:
    """Copy a pack from the kit into this channel."""
    add_pack(find_channel(), name)
    click.echo(f"Added pack {name!r} to the channel.")


@pack.command("update")
@click.argument("name")
@click.option("--force", is_flag=True, help="Overwrite local edits in the channel's pack copy.")
def pack_update(name: str, force: bool) -> None:
    """Update an installed channel pack from the kit."""
    result = update_pack(find_channel(), name, force=force)
    if result.diff:
        click.echo(result.diff, nl=not result.diff.endswith("\n"))
    if result.outcome == "up_to_date":
        click.echo(f"Pack {name!r} is already up to date.")
    elif result.outcome == "baseline_recorded":
        click.echo(f"Pack {name!r} already matches the kit; recorded install baseline.")
    elif result.outcome == "kit_unchanged_local_edits":
        click.echo(f"Pack {name!r} is already at the current kit version; keeping local edits.")
    elif result.outcome == "conflict":
        raise ReelError(
            f"Pack {name!r} has local edits in this channel. "
            f"Commit or save them, then run reel pack update {name} --force to overwrite."
        )
    else:
        click.echo(f"Updated pack {name!r} from the kit.")


@main.command()
def check() -> None:
    """Validate the channel settings and every installed pipeline."""
    root = find_channel()
    check_installed_pack_digests(root)
    warnings = check_channel(root)
    for warning in warnings:
        show_warning(warning)
    click.echo("Channel configuration and pipelines are valid.")


@main.command("new")
@click.argument("video")
@click.option("--pipeline", required=True, help="Pack-prefixed pipeline name, such as demo.text.")
@click.option("--brief", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
def new(video: str, pipeline: str, brief: Path) -> None:
    """Start a video by copying its brief into the channel."""
    new_video(find_channel(), video, pipeline, brief)
    click.echo(f"Created video {video!r} using {pipeline}.")


@main.command()
@click.argument("video")
def handoff(video: str) -> None:
    """Record the exact approved final for handoff."""
    receipt = handoff_video(find_channel(), video)
    click.echo(f"Handed off {video!r}: {receipt.path} (SHA-256 {receipt.sha256}).")


@main.command()
@click.argument("video")
@click.option("--rollback", is_flag=True, help="Restore the saved v1 files before running new stages.")
def upgrade(video: str, rollback: bool) -> None:
    """Upgrade a completed v1 video after appending foreach stages to its pipeline."""
    upgrade_video(find_channel(), video, rollback=rollback)
    if rollback:
        click.echo(f"Restored {video!r} to v1 state.")
    else:
        click.echo(f"Upgraded {video!r} to v2 state. No stages were run.")


@main.command()
@click.argument("video")
def status(video: str) -> None:
    """Show a video's stage progress and review gates."""
    report = video_status(find_channel(), video)
    click.echo(f"G1 revision: {report.g1_revision or 'unrecorded'}")
    for stage, progress in report.stages.items():
        detail = f" — {progress.detail}" if progress.detail else ""
        click.echo(f"{stage}: {progress.status}{detail}")
    for review in report.gates:
        show_review(review)
    if report.error:
        show_warning(f"Cannot inspect the current pipeline: {report.error}")


def show_review(review: GateReview, *, detailed: bool = False) -> None:
    click.echo(f"{review.id} ({review.stage}): {review.status}")
    for name, path in review.paths.items():
        click.echo(f"  {name}: {path}")
    if detailed and review.revision:
        click.echo(f"Revision: {review.revision}")
    if review.error:
        click.echo(f"Review issue: {review.error}")
    if review.note:
        click.echo(f"Last rejection: {review.note}")
    if review.cross_review is not None:
        for line in describe_cross_review(review.cross_review, detailed=detailed):
            click.echo(f"  {line}")
    if detailed and review.playback_error is not None:
        click.echo(f"Playback issue: {review.playback_error}")
    if detailed and review.playback is not None:
        for line in review.playback.describe(waiting=review.status == "waiting"):
            click.echo(line)


@main.group()
def gate() -> None:
    """Inspect pipeline gates and record owner playback."""


@gate.command("show")
@click.argument("video")
@click.argument("gate_id", metavar="[GATE]", required=False)
@click.option("--content/--no-content", default=True, help="Preview gated Markdown and plain-text files.")
@click.option("--full-content", is_flag=True, help="Show verified text without the 32 KiB preview limit.")
def show_pipeline_gate(video: str, gate_id: str | None, content: bool, full_content: bool) -> None:
    """Show the active gate or a gate by ID."""
    if full_content and not content:
        raise click.UsageError("--full-content cannot be used with --no-content.")
    root = find_channel()
    review = show_gate(root, video, gate_id)
    show_review(review, detailed=True)
    if content:
        for name, text in gate_text_artifacts(root, review, full_content=full_content).items():
            click.echo(f"\n--- {name} ---\n{text}")


@gate.command("playback")
@click.argument("video")
@click.argument("revision", metavar="PLAYBACK_REVISION")
@click.argument("criterion")
@click.argument("result", type=click.Choice(["pass", "finding", "unavailable"]))
@click.option("--reason", required=True, help="What was heard or seen, or why playback was unavailable.")
def record_playback(video: str, revision: str, criterion: str, result: PlaybackResult, reason: str) -> None:
    """Record owner playback with sound (or unavailability) for one G3 criterion."""
    record_gate_playback(find_channel(), video, revision, criterion, result, reason)
    click.echo(f"Recorded G3 playback {result} for {criterion!r}. The gate decision is separate.")


@main.command()
@click.argument("video")
@click.argument("gate_id", metavar="GATE")
@click.argument("revision")
@click.option("--accept-defects", is_flag=True, help="Approve despite the open review issues shown.")
@click.option("--reason", help="Why the open review issues are accepted; required with --accept-defects.")
def approve(video: str, gate_id: str, revision: str, accept_defects: bool, reason: str | None) -> None:
    """Approve the exact revision shown for the waiting gate."""
    if accept_defects != (reason is not None):
        raise click.UsageError("--accept-defects and --reason must be given together.")
    decide_gate(find_channel(), video, gate_id, revision, show_warning, accept_reason=reason)
    click.echo(f"Approved gate {gate_id!r}. Run reel tick to continue.")


@main.command()
@click.argument("video")
@click.argument("gate_id", metavar="GATE")
@click.argument("revision")
@click.option("--note", required=True, help="Feedback for the next stage attempt.")
@click.option("--item", help="Reject a specific storyboard drawing, using stage[item].")
def reject(video: str, gate_id: str, revision: str, note: str, item: str | None) -> None:
    """Return the waiting gate's stage for another attempt."""
    decide_gate(find_channel(), video, gate_id, revision, show_warning, note=note, item=item)
    if item is None:
        click.echo(f"Rejected gate {gate_id!r}. Run reel tick to rerun its stage.")
    else:
        click.echo(f"Rejected {item!r} at gate {gate_id!r}. Run reel tick to redraw it.")


def show_warning(message: str) -> None:
    click.echo(f"Warning: {message}", err=True)


@main.command()
@click.argument("video")
@click.option("--retry-item", help="Retry an item, using stage[item].")
def tick(video: str, retry_item: str | None) -> None:
    """Run the remaining stages of a video pipeline."""
    waiting_gate = tick_video(
        find_channel(),
        video,
        show_warning,
        retry_item=retry_item,
        progress_sink=lambda message: click.echo(message, err=True),
    )
    if waiting_gate is None:
        click.echo(f"Video {video!r} is complete.")
    else:
        click.echo(f"Waiting for gate {waiting_gate!r}. Run reel gate show to review it.")
