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
3. Open a **pull request** into `main` from the template and write `Closes #<issue>` to link it.
   Pull requests are merged with a merge commit (`Merge pull request #N from ...`), so every commit
   on the branch lands on `main` as written; keep each one meaningful and fold fixes in before review.
   `git log --first-parent main` shows one line per merged pull request.
4. CI (commit checks, lint, type check, wheel smoke-test, and pytest on Linux and macOS) must pass. The repository owner reviews and merges.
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
The lockfile also includes Vercel's `find-skills`, restored like any other external
skill. From the repository root, restore the pinned project skills:

```bash
npx skills@latest install -a pi --frozen-lockfile
```

Use `-a pi` for OMP: the Skills CLI installs the shared files in `.agents/skills/`,
which OMP scans directly. Reopen OMP from the repository root and use `omp skill list`
to check discovery. Invoke workflow skills explicitly, for example `/skill:to-spec`.
For Claude Code, use `-a claude-code` to create its project-local links; Codex and
Antigravity can read the shared directory. You can also omit `-a` to use the
Skills CLI's agent selection.

To change the pinned skill set, add the desired skills explicitly:

```bash
npx skills@latest add mattpocock/skills -a pi \
  --skill code-review grill-with-docs implement pr tdd to-spec to-tickets triage
```

To update the existing Matt Pocock pins, run
`npx skills@latest update --project --source mattpocock/skills`. Commit changes to
`skills-lock.json`, not the files or links created by the installer.

Do not pass `-g` or enable the old Matt Pocock marketplace plugin in this repo
alongside the CLI installation.

### Sharing a repository-authored skill

Use the reserved `reel-` prefix for skills authored in this repository. For example,
commit `.agents/skills/reel-review/` and, if needed, its Claude Code symlink at
`.claude/skills/reel-review`. Both are already allowed by `.gitignore`; do not use
this prefix for skills installed from external sources. Keep the rules in the
repository root: Pi also applies ignore files inside its skill discovery directories.

## Dependencies

Dependabot opens a weekly grouped pull request for Python packages and one for
GitHub Actions. Review it like any other pull request.
