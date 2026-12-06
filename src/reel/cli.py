from pathlib import Path

import click
from click.core import Context

from reel import __version__
from reel.channel import ReelError, find_channel, init_channel
from reel.pack import add_pack, check_installed_pack_digests, update_pack
from reel.pipeline import check_channel
from reel.positioning import approve_g1, read_active_g1_revision, read_g1_draft
from reel.video import new_video, tick_video, video_status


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
def approve_positioning(revision: str, owner: str) -> None:
    """Approve the reviewed revision and apply it to new videos."""
    approve_g1(find_channel(), revision, owner)
    click.echo(f"Approved and applied G1 revision {revision}.")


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
def status(video: str) -> None:
    """Show a video's recorded stage progress."""
    for stage, progress in video_status(find_channel(), video).items():
        detail = f" — {progress.error}" if progress.error else ""
        click.echo(f"{stage}: {progress.status}{detail}")


def show_warning(message: str) -> None:
    click.echo(f"Warning: {message}", err=True)


@main.command()
@click.argument("video")
def tick(video: str) -> None:
    """Run the remaining stages of a video pipeline."""
    tick_video(find_channel(), video, show_warning)
    click.echo(f"Video {video!r} is complete.")
