import pytest

from reel.video import StageState, stage_action


@pytest.mark.parametrize(
    ("status", "failures", "max_retries", "stale", "expected"),
    [
        ("pending", 0, 0, False, "run"),
        ("running", 0, 0, False, "run"),
        ("failed", 1, 1, False, "run"),
        ("failed", 2, 1, False, "exhausted"),
        ("running", 2, 1, False, "exhausted"),
        ("complete", 2, 1, False, "skip"),
        ("complete", 2, 1, True, "run"),
    ],
)
def test_stage_action_respects_status_and_retry_limit(status, failures, max_retries, stale, expected):
    progress = StageState(status=status, failures=failures)

    assert stage_action(progress, max_retries, stale=stale) == expected
