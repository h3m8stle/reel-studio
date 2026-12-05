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
4. CI (pytest) must pass. The repository owner reviews and merges.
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
  and length in the `commit-msg` hook.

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
uv run ruff check --fix .   # lint (line-length 110)
uv run ruff format .        # format
uv run mypy                 # strict type check of src/, with the pydantic plugin
```

Install the git hooks once so they run before every commit (and check each commit message):

```bash
uv run pre-commit install
```

## Dependencies

Dependabot opens a weekly grouped pull request for Python packages and one for
GitHub Actions. Review it like any other pull request.
