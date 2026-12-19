# Contributing

## Language

| What | Language |
|---|---|
| Code, comments, docstrings, CLI messages, file names, every file in the repo | English |
| Commit messages, branch names, labels | English |
| Issue and pull request titles and bodies on GitHub | Vietnamese |

## Workflow

1. Every change starts with an **issue** (template "Feature / Module" or "Bug report").
2. Branch from `main`, named by kind of work and issue number:
   - `feat/<issue>-<short-slug>`, for example `feat/3-audit-log`
   - `fix/<issue>-<short-slug>`
   - likewise `chore/`, `docs/`, `refactor/`, `test/`
3. Open a **draft pull request** into `main` from the template and write `Closes #<issue>` to link it.
   Pull requests are merged with a merge commit (`Merge pull request #N from ...`), so every commit
   on the branch lands on `main` as written; keep each one meaningful and fold fixes in before review.
   `git log --first-parent main` shows one line per merged pull request.
4. Push fixes while the PR is a draft. Once an independent reviewer records Standards and Spec OK
   for the current base and head, the coordinator runs
   `bash scripts/review-ci.sh ready <pr> <reviewed-base-sha> <reviewed-head-sha>`.
   This publishes a review status for those refs and moves the draft to Ready, triggering full CI.
   Use the authenticated coordinator CLI; the Ready button alone does not record a review verdict.
   If more changes are needed, run `gh pr ready <pr> --undo` before pushing, then repeat review
   and Ready. Returning to Draft invalidates the prior review status even if the head stays
   unchanged. If only `main` advanced, the old base still needs rechecking.
   For fork PRs, use a fresh branch update/Ready from a trusted maintainer and follow GitHub's
   normal workflow approval rules; do not use a privileged workflow to run PR code.
   Before merging, the repository owner must approve the PR, `CI result` must
   pass, and all branch protection requirements must be met. The owner may merge
   or explicitly ask an agent to merge on their behalf. Agents must not bypass
   branch protection.
5. One concern per pull request; each one passes its tests on its own and does not depend on an unmerged pull request.

## Commits

Follow [Conventional Commits](https://www.conventionalcommits.org/), in English, imperative mood:

```
<type>(<scope>): <summary>

<body: why, not what>
```

- `type`: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `ci`
- `scope`: the module, for example `spend`, `checks`, `engine`
- Example: `feat(spend): reserve budget before a paid stage runs`
- Subject: at most 72 characters, in English.
- [Commitizen](https://commitizen-tools.github.io/commitizen/) (`cz check`) enforces the format
  and length in the `commit-msg` hook locally, and in CI on pull requests (where un-squashed
  `fixup!` / `squash!` / `amend!` commits are rejected).

## Labels

| Label | Use |
|---|---|
| `feat`, `fix`, `refactor`, `docs`, `chore`, `ci` | Kind of work |
| `core`, `agents`, `positioning`, `pipeline`, `review`, `gates`, `cli` | Code area |

## Tests

- `uv run pytest` runs the suite in parallel (`pytest-xdist`, `-n auto`).
- `uv run pytest --cov` adds a coverage report; CI always prints it.
- Pass `-n 0` to run serially, for example when debugging with `pdb`.

## Lint, format and types

CI fails on any of these. Settings live in `pyproject.toml`.

```bash
uv run ruff check --fix .   # lint, naming (N), pytest style (PT), security (S); line-length 110
uv run ruff format .        # format
uv run mypy                 # strict type check of src/, with the pydantic plugin and type stubs
uv build --wheel            # wheel packaging smoke-test
```

Install the git hooks once so they run before every commit (and check each commit message):

```bash
uv run pre-commit install
```

## Agent skills

The agent workflow in `AGENTS.md` uses [Matt Pocock's skills](https://github.com/mattpocock/skills).
Use the Skills CLI to manage project skills for OMP, Codex, Antigravity CLI, and
Claude Code. From the repository root, restore the versions pinned in
`skills-lock.json`, including Vercel's `find-skills`:

```bash
npx skills@latest install -a pi claude-code --frozen-lockfile
```

`pi` selects the shared `.agents/skills/` directory read by OMP, Codex, and
Antigravity CLI. `claude-code` also creates project-local links in
`.claude/skills/`; omit it if you do not use Claude Code. Reopen OMP from the
repository root and run `omp skill list` to check discovery. Invoke workflow
skills explicitly, for example `/skill:to-spec`.

To change the pinned skill set, add the desired skills explicitly:

```bash
npx skills@latest add mattpocock/skills -a pi \
  --skill code-review grill-with-docs implement pr tdd to-spec to-tickets triage
```

To update the existing Matt Pocock pins, run
`npx skills@latest update --project --source mattpocock/skills`. Commit changes to
`skills-lock.json`, not the files or links created by the installer.

If you previously enabled the Matt Pocock marketplace plugin yourself, disable it
for this repository to avoid loading a second copy. The project no longer enables
the Claude Code or Codex plugin or registers a separate Antigravity vendor clone.
Do not pass `-g` when installing project skills.

### OMP model routing

From the repository root, OMP defaults to GPT-6.3 Astra Medium for the main
session, GPT-6.2 Sol Medium for workers using the `task` role, and GPT-6 Luna
Medium for scouts. The main agent keeps its selected model even when it starts
implementing; the `task` role does not switch it. Use `--model` and `--thinking`
to override the main session. Use `omp --config .omp/quality-first.yml` for
Astra High in the main session and Astra Medium for `task` workers.

Interactive sessions enable the Astra High advisor by default. It reviews
completed runs without making the main agent wait for its backlog. Run
`/advisor off` to disable it for the current session. The advisor uses additional
model quota and does not replace independent PR review.

Project defaults restrict ordinary chat model selection to Codex OAuth without
restricting standalone `omp search`. To restrict ancillary calls to the active
provider in an interactive session, launch with `omp --offline`. Do not use
that flag for standalone search: standalone search has no active session
provider to match.

### Sharing a repository-authored skill

Use the reserved `reel-` prefix for skills authored in this repository. For example,
commit `.agents/skills/reel-review/` and, if needed, its Claude Code symlink at
`.claude/skills/reel-review`. Both are already allowed by `.gitignore`; do not use
this prefix for skills installed from external sources. Keep the rules in the
repository root: Pi also applies ignore files inside its skill discovery directories.

## Dependencies

Dependabot opens a weekly grouped pull request for Python packages and one for
GitHub Actions. Review it like any other pull request.
