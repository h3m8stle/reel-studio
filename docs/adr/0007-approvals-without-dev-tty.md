# Approvals without /dev/tty

The previous harness required every approval to be typed on a real `/dev/tty`, so that
an agent could never approve its own work (`src/reel/tty.py`). With one user and no
sandbox this guards little and gets in the way of scripting. `reel approve` and
`reel reject` are ordinary commands; the harness refuses them only when they are run
from inside a stage it started.
