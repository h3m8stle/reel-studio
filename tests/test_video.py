import pytest

from reel.video import StageState, stage_action


@pytest.mark.parametrize(
    ("status", "failures", "max_retries", "expected"),
    [
        ("pending", 0, 0, "run"),
        ("running", 0, 0, "run"),
        ("failed", 1, 1, "run"),
        ("failed", 2, 1, "exhausted"),
        ("running", 2, 1, "exhausted"),
        ("complete", 2, 1, "skip"),
    ],
)
def test_stage_action_respects_status_and_retry_limit(status, failures, max_retries, expected):
    progress = StageState(status=status, failures=failures)

    assert stage_action(progress, max_retries) == expected
