from importlib.metadata import version

import reel


def test_package_version_matches_installed_distribution():
    assert reel.__version__ == version("reel")
