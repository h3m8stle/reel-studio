import pytest

from reel.channel import ReelError
from reel.pipeline import Artifact, CommandStage
from reel.video import (
    AttemptState,
    ItemPlan,
    StageInputs,
    StageReport,
    StageState,
    plan_item_attempt,
    stage_action,
)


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


@pytest.mark.parametrize(
    ("report", "same_inputs", "retry", "expected"),
    [
        ("complete", True, False, None),
        ("failed", True, False, "exhausted"),
        ("running", True, False, "exhausted"),
        ("failed", True, True, 0),
        ("failed", False, False, 0),
        ("modified", True, False, "Restore it or run reel tick"),
        ("modified", True, True, 0),
        ("missing", True, True, "Restore the approved artifact"),
    ],
)
def test_plan_item_attempt(report, same_inputs, retry, expected):
    stage = CommandStage(
        id="render", executor="command", command=["true"], produces={"clip": Artifact(path="clip.txt")}
    )
    fingerprint = "a" * 64
    attempt = AttemptState(
        status=report if report in {"running", "failed"} else "complete",
        failures=1,
        attempt_fingerprint=fingerprint if same_inputs else "b" * 64,
    )
    work = ItemPlan(StageInputs({}, {}, fingerprint, {}, ""), StageReport(report, "Artifact changed"))

    if isinstance(expected, str) and expected != "exhausted":
        with pytest.raises(ReelError, match=expected):
            plan_item_attempt(
                stage, "intro", attempt, work, 0, retry=retry, preserve_approved_text=True, video_name="rain"
            )
    else:
        decision = plan_item_attempt(
            stage, "intro", attempt, work, 0, retry=retry, preserve_approved_text=True, video_name="rain"
        )
        assert decision == expected
