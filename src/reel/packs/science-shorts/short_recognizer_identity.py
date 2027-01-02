"""Check the unchanged recognizer and include runtime versions in the Short receipt key."""

import json
import sys
from importlib.metadata import distributions
from runpy import run_path

if __name__ == "__main__":
    sys.argv[1:] = ["--check"]
    try:
        run_path("recognize.py", run_name="__main__")
    except SystemExit as result:
        if result.code != 0:
            raise
    print(json.dumps([sys.version, sorted((dist.name, dist.version) for dist in distributions())]))
