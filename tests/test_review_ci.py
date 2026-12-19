import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASE = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
PR = "7"
ACTOR = "42"
REPO = "owner/repo"


@pytest.fixture
def github_cli(tmp_path, monkeypatch):
    calls = tmp_path / "calls.jsonl"
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
responses = json.loads(os.environ['TEST_GITHUB_RESPONSES'])
with open(os.environ['TEST_GITHUB_CALLS'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if args[:2] == ['api', 'graphql']:
    key = 'graphql'
elif args[:3] == ['api', '--method', 'POST']:
    key = 'post'
elif args[:2] == ['pr', 'ready']:
    key = 'ready'
elif args[:3] == ['api', '--paginate', '--slurp']:
    key = 'statuses'
elif args[0] == 'api' and '/pulls/' in args[1]:
    key = 'pull'
elif args[0] == 'api' and '/git/commits/' in args[1]:
    key = 'merge'
else:
    raise SystemExit(f'Unexpected GitHub command: {args}')
print(json.dumps(responses[key]))
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("TEST_GITHUB_CALLS", str(calls))

    def invoke(mode, responses, *, args=None, repo=REPO):
        defaults = {
            "graphql": [review_page(isDraft=mode == "ready")],
            "merge": merge_commit(),
        }
        monkeypatch.setenv("TEST_GITHUB_RESPONSES", json.dumps(defaults | responses))
        monkeypatch.setenv("GITHUB_REPOSITORY", repo)
        if args is None:
            args = [mode, PR, BASE, HEAD]
            if mode == "verify":
                args.extend((ACTOR, MERGE))
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/review-ci.sh"), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )
        log = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        return result, [json.loads(line) for line in log]

    return invoke


def pull(**overrides):
    return {
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": BASE},
        "head": {"sha": HEAD},
        "merge_commit_sha": MERGE,
        **overrides,
    }


def merge_commit(*parents):
    return {"sha": MERGE, "parents": [{"sha": sha} for sha in parents or (BASE, HEAD)]}


def status(*, draft="initial", **overrides):
    return {
        "context": "reel/review-ok",
        "state": "success",
        "description": f"pr={PR} base={BASE} draft={draft}",
        "creator": {"id": int(ACTOR)},
        **overrides,
    }


def review_page(*, next_page=False, resolved=True, tip=BASE, draft=None, requested=False, **overrides):
    return {
        "data": {
            "repository": {
                "ref": {"target": {"oid": tip}},
                "pullRequest": {
                    "state": "OPEN",
                    "isDraft": True,
                    "baseRefName": "main",
                    "baseRefOid": BASE,
                    "headRefOid": HEAD,
                    "reviewDecision": None,
                    "latestOpinionatedReviews": {
                        "nodes": [{"state": "CHANGES_REQUESTED"}] if requested else [],
                        "pageInfo": {"hasNextPage": False},
                    },
                    "timelineItems": {"nodes": [{"id": draft}] if draft else []},
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": next_page},
                        "nodes": [{"isResolved": resolved}],
                    },
                    **overrides,
                },
            }
        }
    }


def test_ready_records_exact_review_before_promoting_draft(github_cli):
    result, calls = github_cli("ready", {"graphql": [review_page(draft="draft-2")], "post": {}, "ready": {}})
    assert result.returncode == 0, result.stderr
    assert calls[1] == [
        "api",
        "--method",
        "POST",
        f"repos/{REPO}/statuses/{HEAD}",
        "-f",
        "state=success",
        "-f",
        "context=reel/review-ok",
        "-f",
        f"description=pr={PR} base={BASE} draft=draft-2",
    ]
    assert calls[2] == ["pr", "ready", PR, "--repo", REPO]


@pytest.mark.parametrize(
    "pages",
    [
        [review_page(headRefOid="d" * 40)],
        [review_page(baseRefOid="d" * 40)],
        [review_page(tip="d" * 40)],
        [review_page(baseRefName="other")],
        [review_page(isDraft=False)],
        [review_page(reviewDecision="CHANGES_REQUESTED")],
        [review_page(requested=True)],
        [review_page(next_page=True)],
        [review_page(next_page=True, resolved=False), review_page()],
        [review_page() | {"errors": [{"message": "GraphQL read failed"}]}],
    ],
)
def test_ready_does_not_publish_status_or_promote_unreviewable_revision(github_cli, pages):
    result, calls = github_cli("ready", {"graphql": pages})
    assert result.returncode == 1
    assert "review eligibility changed" in result.stderr
    assert len(calls) == 1


@pytest.mark.parametrize(("event", "record"), [(None, "initial"), ("draft-2", "draft-2")])
def test_verify_accepts_exact_refs_and_status_from_ready_actor(github_cli, event, record):
    result, _ = github_cli(
        "verify",
        {
            "graphql": [review_page(isDraft=False, draft=event)],
            "pull": pull(),
            "statuses": [[status(draft=record)]],
        },
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "live",
    [
        pull(draft=True),
        pull(head={"sha": "d" * 40}),
        pull(base={"ref": "main", "sha": "d" * 40}),
        pull(merge_commit_sha="d" * 40),
        pull(merge_commit_sha=None),
    ],
)
def test_verify_rejects_changed_revision(github_cli, live):
    result, calls = github_cli("verify", {"pull": live})
    assert result.returncode == 1
    assert "reviewed refs, or GitHub test merge changed" in result.stderr
    assert len(calls) == 2


@pytest.mark.parametrize(
    "page",
    [
        review_page(isDraft=False, tip="d" * 40),
        review_page(isDraft=False, reviewDecision="CHANGES_REQUESTED"),
        review_page(isDraft=False, requested=True),
        review_page(isDraft=False, resolved=False),
    ],
)
def test_verify_rechecks_main_and_review_eligibility(github_cli, page):
    result, calls = github_cli("verify", {"graphql": [page]})
    assert result.returncode == 1
    assert "review eligibility changed" in result.stderr
    assert len(calls) == 1


@pytest.mark.parametrize(
    "merge",
    [merge_commit("d" * 40, HEAD), merge_commit(BASE), merge_commit(HEAD, BASE)],
)
def test_verify_requires_the_reviewed_test_merge_parents(github_cli, merge):
    result, calls = github_cli("verify", {"pull": pull(), "merge": merge})
    assert result.returncode == 1
    assert "does not contain the exact reviewed parents" in result.stderr
    assert len(calls) == 3


def test_verify_requires_fresh_signal_for_current_draft_cycle(github_cli):
    result, _ = github_cli(
        "verify",
        {
            "graphql": [review_page(isDraft=False, draft="draft-2")],
            "pull": pull(),
            "statuses": [[status(draft="draft-1")]],
        },
    )
    assert result.returncode == 1
    assert "has not recorded review OK for these exact PR refs" in result.stderr


@pytest.mark.parametrize(
    ("args", "repo"),
    [
        (["ready", "--other", BASE, HEAD], REPO),
        (["verify", PR, BASE, HEAD, "not-an-id", MERGE], REPO),
        (["ready", PR, BASE, HEAD], "owner/.."),
        (["ready", PR, BASE, HEAD], "-owner/repo"),
        (["ready", PR, BASE, HEAD], "owner/-repo"),
    ],
)
def test_invalid_cli_input_does_not_call_github(github_cli, args, repo):
    result, calls = github_cli("ready", {}, args=args, repo=repo)
    assert result.returncode == 1
    assert calls == []


@pytest.mark.parametrize(
    "statuses",
    [
        [],
        [status(description=f"pr={PR} base={'d' * 40} draft=initial")],
        [status(description=f"pr=8 base={BASE} draft=initial")],
        [status(creator={"id": 43})],
        [status(state="failure"), status()],
    ],
)
def test_verify_rejects_missing_stale_or_replaced_review_status(github_cli, statuses):
    result, _ = github_cli("verify", {"pull": pull(), "statuses": [statuses]})
    assert result.returncode == 1
    assert "has not recorded review OK for these exact PR refs" in result.stderr
