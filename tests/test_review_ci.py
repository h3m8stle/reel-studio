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

    def invoke(mode, responses):
        monkeypatch.setenv("TEST_GITHUB_RESPONSES", json.dumps(responses))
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
        return result, [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]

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


def status(**overrides):
    return {
        "context": "reel/review-ok",
        "state": "success",
        "description": f"pr={PR} base={BASE}",
        "creator": {"id": int(ACTOR)},
        **overrides,
    }


def review_page(*, next_page=False, resolved=True, **overrides):
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "state": "OPEN",
                    "isDraft": True,
                    "baseRefName": "main",
                    "baseRefOid": BASE,
                    "headRefOid": HEAD,
                    "reviewDecision": None,
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": next_page},
                        "nodes": [{"isResolved": resolved}],
                    },
                    **overrides,
                }
            }
        }
    }


def test_ready_records_exact_review_before_promoting_draft(github_cli):
    result, calls = github_cli("ready", {"graphql": [review_page()], "post": {}, "ready": {}})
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
        f"description=pr={PR} base={BASE}",
    ]
    assert calls[2] == ["pr", "ready", PR, "--repo", REPO]


@pytest.mark.parametrize(
    "pages",
    [
        [review_page(headRefOid="d" * 40)],
        [review_page(baseRefOid="d" * 40)],
        [review_page(isDraft=False)],
        [review_page(reviewDecision="CHANGES_REQUESTED")],
        [review_page(next_page=True)],
        [review_page(next_page=True, resolved=False), review_page()],
    ],
)
def test_ready_does_not_publish_status_or_promote_unreviewable_revision(github_cli, pages):
    result, calls = github_cli("ready", {"graphql": pages})
    assert result.returncode == 1
    assert "Expected the reviewed draft revision" in result.stderr
    assert len(calls) == 1


def test_verify_accepts_exact_refs_and_status_from_ready_actor(github_cli):
    result, _ = github_cli("verify", {"pull": pull(), "statuses": [[status()]]})
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "live",
    [
        pull(draft=True),
        pull(head={"sha": "d" * 40}),
        pull(base={"ref": "main", "sha": "d" * 40}),
        pull(merge_commit_sha="d" * 40),
    ],
)
def test_verify_rejects_changed_revision(github_cli, live):
    result, calls = github_cli("verify", {"pull": live})
    assert result.returncode == 1
    assert "reviewed refs, or GitHub test merge changed" in result.stderr
    assert len(calls) == 1


@pytest.mark.parametrize(
    "statuses",
    [
        [],
        [status(description=f"pr={PR} base={'d' * 40}")],
        [status(description=f"pr=8 base={BASE}")],
        [status(creator={"id": 43})],
        [status(state="failure"), status()],
    ],
)
def test_verify_rejects_missing_stale_or_replaced_review_status(github_cli, statuses):
    result, _ = github_cli("verify", {"pull": pull(), "statuses": [statuses]})
    assert result.returncode == 1
    assert "has not recorded review OK for these exact PR refs" in result.stderr
