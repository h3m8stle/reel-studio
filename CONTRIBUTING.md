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
They are turned on for this project only, never globally: each agent below loads them inside this
repo and nowhere else. Set them up once per machine for each agent you use.

| Agent | Set up | Turned on here by | Update |
|---|---|---|---|
| Claude Code | Accept the prompt to install `mattpocock-skills` when you first open the repo | `.claude/settings.json` | Automatic |
| Codex | `codex plugin marketplace add mattpocock/skills` and `codex plugin add mattpocock-skills@mattpocock`, then set `enabled = false` under `[plugins."mattpocock-skills@mattpocock"]` in `~/.codex/config.toml`; trust the repo when Codex asks | `.codex/config.toml` | Automatic, at startup |
| Antigravity CLI (`agy`) | `git clone --depth 1 https://github.com/mattpocock/skills.git .agents/vendor/mattpocock-skills` (ignored by git) | `.agents/skills.json` | `git -C .agents/vendor/mattpocock-skills pull` |

Do not also install the skills globally (`agy plugin install`, a copy in `~/.agents/skills`, ...):
every skill would then appear twice in this repo and leak into other projects.

### Shared skill discovery

The Vercel `find-skills` skill ships with the repository. Codex and Antigravity
read [the shared skill](.agents/skills/find-skills/SKILL.md) directly. Claude Code
uses the relative symlink at `.claude/skills/find-skills`, which requires
a checkout that preserves Git symlinks. The [skill lock](skills-lock.json) records
the upstream commit and content hash. See the [license](docs/agents/licenses/find-skills.txt).

## Dependencies

Dependabot opens a weekly grouped pull request for Python packages and one for
GitHub Actions. Review it like any other pull request.
