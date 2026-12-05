# AGENTS.md

`reel` is a Python 3.12 CLI that orchestrates AI video production for a channel.
Package in `src/reel/`, tests in `tests/`, managed with `uv`.

## Python engineering

Read the [Python engineering rules](docs/agents/python-engineering.md) before
adding or moving files or directories under `src/reel/` or `tests/`, and
before implementing or reviewing Python changes. The guide covers layout, CLI
and harness boundaries, tests, and performance evidence.

## Commands

```bash
uv sync                               # install
uv run pytest                         # tests, in parallel; -n 0 to run serially
uv run ruff check --fix . && uv run ruff format .
uv run mypy                           # strict
uv run pre-commit run --all-files     # everything CI checks
```

## Language

- English: every file in the repo (code, docs, templates, file names), commit
  messages, branch names, labels.
- Vietnamese: issue and pull request titles, and their bodies under the templates'
  English headings.

## Workflow

1. Issue first, then branch `feat/<issue>-<slug>` (or `fix/`, `chore/`, `docs/`, ...).
2. Commits: Conventional Commits, English, subject at most 72 characters; the
   `commit-msg` hook checks it. Pull requests are merged with a merge commit, so every
   commit lands on `main`: make each one a complete, meaningful step. Fold corrections
   into the commit they fix (`git commit --fixup <sha>`, then
   `GIT_SEQUENCE_EDITOR=: git rebase -i --autosquash main`) before asking for review.
3. Pull request into `main` with `Closes #<issue>`, one concern, passing on its own.
4. Before opening an issue or a pull request, read `.github/AGENT_GUIDE.md`.

## Boundaries

- Never: merge a pull request, push to `main`, commit secrets, edit `uv.lock` by hand,
  skip or weaken a check (`--no-verify`, `# type: ignore`, `noqa`) to get green.
- Ask first: add or upgrade a dependency, change CI, change a channel file format.

## Agent skills

### Issue tracker

GitHub Issues on `hungify/reel-studio`, through the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default roles, each label named after its role (`needs-triage`, `needs-info`,
`ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.

### Skill workflow

Skills are named here as in Claude Code and Antigravity CLI (`/to-spec`); in Codex, call
them with `$` (`$to-spec`). The skills are turned on for this project only;
setup per tool is in `CONTRIBUTING.md`.

1. `/grill-with-docs`: settle the plan with the owner before any code.
2. `/to-spec`: publish the agreed plan as a spec issue.
3. `/to-tickets`: split the spec into one issue per vertical slice.
4. `/implement #<issue>`: once per issue, on its own `feat/<issue>-<slug>` branch (see
   Workflow above), then one pull request.
5. The owner reviews and merges the pull request.

Do not use `/implement-spec`: it builds a whole spec on one integration branch, which
breaks one issue, one pull request.

### Skills versus repo templates

Repo rules win when a skill brings its own format:

- Issues from `/to-spec`, `/to-tickets` and `/triage` use `.github/ISSUE_TEMPLATE/`
  headings and follow `.github/AGENT_GUIDE.md`, in place of the skill's issue template.
- Pull request bodies, including from `/pr`, use `.github/pull_request_template.md`.
  The `/pr` skill's diagrams may go inside **Changes**; its own headings are not used.
- Issue and pull request titles and bodies are in Vietnamese, as in Language above.
