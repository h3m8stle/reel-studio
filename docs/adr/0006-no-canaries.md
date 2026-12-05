# No canaries

The previous harness could plant fake defective items at a gate to measure whether the
human reviewer was really reviewing, and blocked automatic gates when canaries were
missed (`src/reel/canaries.py`). `reel` has a single reviewer, the owner, who has no
reason to test themselves, so canaries are dropped. Readiness for automatic gates
(phase v4) relies on rubric calibration and the human review history instead.
