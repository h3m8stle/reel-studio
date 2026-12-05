from click.testing import CliRunner

from reel import __version__
from reel.cli import main


def test_version_option_prints_the_package_version():
    result = CliRunner().invoke(main, ["--version"])
    assert result.exit_code == 0
    assert result.output == f"reel, version {__version__}\n"
