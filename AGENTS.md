# AGENTS.md

`reel` is a Python 3.12 CLI that orchestrates AI video production for a channel.
Package in `src/reel/`, tests in `tests/`, managed with `uv`.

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
