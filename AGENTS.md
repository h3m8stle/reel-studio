# AGENTS.md

`reel` is a Python 3.12 CLI that orchestrates AI video production for a channel.
Package in `src/reel/`, tests in `tests/`, managed with `uv`.

## Python engineering

Apply this core checklist on every Python change (loaded identically by Codex,
Claude Code, and Antigravity):

- **CLI vs harness**: keep Click callbacks thin (arguments, options, messages,
  exit codes); pass typed Python values into the harness.
- **Validation & typing**: load YAML only with `yaml.safe_load` or a
  `yaml.SafeLoader` subclass and validate strictly (`extra="forbid"`). Import
  `yaml` and `jsonschema` normally using the installed type stubs—never bypass
  `mypy` with `import_module` or `Any`.
- **Security boundaries** (`ADR-0002`, `ADR-0007`): keep harness-managed paths
  and identifiers (`uses`, `produces`, pack/pipeline/video names) relative
  without `..`, control characters, or escaping symlinks (user-chosen external
  CLI paths like `reel init <dir>` or `reel new --brief <file>` may be absolute
  and are resolved at the CLI boundary); invoke subprocesses with `list[str]`,
  `shell=False`, and `--` before user-supplied names/paths; never dump
  `os.environ` into `state.json`, artifacts, or logs; keep the stage env guard
  so running stages cannot call `reel approve` or `reel reject`.
- **Staging & recovery**: capture the stage fingerprint before running, execute
  in staging, and promote only after blocking checks pass.
- **Tests**: verify CLI commands via `CliRunner.invoke` with per-test
  `tmp_path` fixtures safe for `pytest-xdist`.

Read [Python engineering rules](docs/agents/python-engineering.md) for full
layout, recovery, and design rules, and
[Python performance changes](docs/agents/python-performance.md) when optimizing
performance.

## Commands

```bash
uv sync                               # install
uv run pytest                         # tests, in parallel; -n 0 to run serially
uv run ruff check --fix . && uv run ruff format .
uv run mypy                           # strict (src/)
uv run pre-commit run --all-files     # ruff check, ruff format, mypy hooks
uv build --wheel                      # wheel packaging smoke-test
```

CI also runs `uv run cz check` (plus a 72-char subject limit) on PR commits and
runs `pytest` on both Linux and macOS.

## Workflow & language

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full language table, branch
types, commit format, and labels. Key rules for agents:

1. **Language**: English for all repo files, commit messages, branch names, and
   labels; Vietnamese for GitHub issue and PR titles and bodies (under the
   templates' English headings).
2. **Branch & commits**: issue first, then branch `<type>/<issue>-<slug>`.
   Conventional Commits in English, subject at most 72 characters (checked by
   the `commit-msg` hook and CI). PRs merge with a merge commit, so fold fixes
   with `git commit --fixup <sha>` and
   `GIT_SEQUENCE_EDITOR=: git rebase -i --autosquash main` before review; CI
   rejects un-squashed `fixup!` commits.
3. **Issues & PRs**: read [.github/AGENT_GUIDE.md](.github/AGENT_GUIDE.md)
   before opening an issue or PR. One concern per PR into `main`, with
   `Closes #<issue>`, passing on its own.

## Boundaries

- **Never**: push directly to `main`, commit secrets, edit `uv.lock` by hand,
  skip or weaken a check (`--no-verify`, `# type: ignore`, `noqa`) to get green.
- **Ask first**: add or upgrade a dependency, change CI, change a channel file
  format.
- **PR review mode**: when asked to review a pull request, stay read-only—read
  the diff, report findings, or post review / inline comments only. Never edit
  code, commit, or push to the PR branch unless the owner explicitly asks for
  changes.

## Agent skills

- **Issue tracker**: GitHub Issues on `hungify/reel-studio`, through `gh`. See
  [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).
- **Triage labels**: `needs-triage`, `needs-info`, `ready-for-agent`,
  `ready-for-human`, `wontfix`. See
  [docs/agents/triage-labels.md](docs/agents/triage-labels.md).
- **Domain docs**: `GLOSSARY.md` and `docs/adr/` at the repo root. See
  [docs/agents/domain.md](docs/agents/domain.md).

### Skill workflow

Skills are named here as in Claude Code and Antigravity CLI (`/to-spec`); in
Codex, call them with `$` (`$to-spec`). Per-tool setup is in
[CONTRIBUTING.md](CONTRIBUTING.md).

1. `/grill-with-docs`: settle the plan with the owner before any code.
2. `/to-spec`: publish the agreed plan as a spec issue.
3. `/to-tickets`: split the spec into one issue per vertical slice.
4. `/implement #<issue>`: once per issue, on its own branch, then one PR.
5. The owner approves the PR. Agents may merge only under the
   [merge rules in CONTRIBUTING.md](CONTRIBUTING.md#workflow).

Do not use `/implement-spec`: it builds a whole spec on one integration branch,
breaking one issue, one PR.

### Skills versus repo templates

Repo rules win when a skill brings its own format:

- Issues from `/to-spec`, `/to-tickets`, and `/triage` use
  `.github/ISSUE_TEMPLATE/` headings and follow `.github/AGENT_GUIDE.md`.
- PR bodies, including from `/pr`, use `.github/pull_request_template.md`
  (`/pr` diagrams may go inside **Changes**; its own headings are not used).
- Issue and PR titles and bodies stay in Vietnamese.
