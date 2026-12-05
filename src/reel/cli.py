import click

from reel import __version__


@click.group()
@click.version_option(__version__, prog_name="reel")
def main() -> None:
    """Orchestrate AI video production for a channel."""
