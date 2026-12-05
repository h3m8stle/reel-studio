# Sources for Python engineering guidance

## Command and process boundaries

- In Alistair Cockburn's original ports and adapters paper, adapters translate between
  external systems and application calls. The application can then be exercised without
  a live external system. In `reel`, keep argument parsing and terminal output in Click,
  call typed pipeline operations from commands, and use the shared agent interface from
  ADR 0010 for agent-specific subprocess behavior.
  [Ports and adapters paper](https://alistair.cockburn.us/hexagonal-architecture/),
  [ADR 0010](../adr/0010-one-agent-interface-with-several-adapters.md)
- Click handles `ClickException` at the command entry point, where it prints the message
  and exits with the exception's code. `CliRunner.invoke()` captures command results and
  changes interpreter-wide state. Keep Click error translation at the command boundary
  and exercise exit codes and output with `CliRunner`. Use a per-test `tmp_path` for
  channel files and the process workers already configured for pytest.
  [Click exception handling](https://click.palletsprojects.com/en/stable/exceptions/),
  [Click testing](https://click.palletsprojects.com/en/stable/testing/),
  [pytest temporary directories](https://docs.pytest.org/en/stable/how-to/tmp_path.html)
- Python's `subprocess.run()` supports an explicit working directory, timeout, and exit
  status handling. Its timeout kills and waits for the immediate child, and initial
  process creation can delay timeout reporting. For `reel`, keep invocation settings
  with the adapter and check staged files before promotion, as ADR 0013 requires. Test
  that a zero exit code with missing output fails the stage.
  [Python subprocess management](https://docs.python.org/3.12/library/subprocess.html#subprocess.run),
  [ADR 0013](../adr/0013-agent-stages-return-files-not-answers.md)

## Validation

- PyYAML's `safe_load` limits object construction to safe types. A successful
  load still needs contract validation. For files with a declared JSON Schema,
  use the matching validator and report where validation failed. When profiling
  repeated validation against the same schema, consider reusing a validator
  after checking the schema.
  [PyYAML loading functions](https://pyyaml.org/wiki/PyYAMLDocumentation),
  [jsonschema validation](https://python-jsonschema.readthedocs.io/en/stable/validate/)

- Pydantic can coerce input by default. Strictness can be chosen per validation call,
  field, or model, and rules can differ for Python and JSON input. Validate parsed channel
  inputs at the read boundary and test both accepted and rejected values using the same
  input representation that the loader uses. Match coercion to the existing file
  contract. `model_construct()` bypasses validation, and normal validation can be faster
  for simple models. Keep validation on incoming data.
  [Pydantic strict mode](https://pydantic.dev/docs/validation/latest/concepts/strict_mode/),
  [Pydantic model construction](https://pydantic.dev/docs/validation/latest/concepts/models/#creating-models-without-validation)

## Performance

- Python's `perf_counter()` measures elapsed time, including waiting. `cProfile` records
  call counts and time spent in Python call paths. `timeit` repeats small code snippets.
  For `reel`, compare repeated runs of the same command on the same fixture and Python
  version. Time a fresh process for CLI startup and measure agent subprocess or file
  work separately when it dominates elapsed time. Use `cProfile` to locate expensive
  call paths and `timeit` to compare isolated Python operations.
  [Python performance counter](https://docs.python.org/3.12/library/time.html#time.perf_counter),
  [Python profilers](https://docs.python.org/3.12/library/profile.html),
  [Python timeit](https://docs.python.org/3.12/library/timeit.html)
- `uv run` checks the lockfile and syncs the project environment before running a
  command. `--locked` makes a stale lockfile an error. Use the lockfile to reproduce the
  environment and sync it before timing the installed command so environment preparation
  stays outside the startup measurement.
  [uv locking and syncing](https://docs.astral.sh/uv/concepts/projects/sync/#automatic-lock-and-sync)

## Rule discovery

- Codex reads the root `AGENTS.md` for repository instructions. Claude Code
  reads the same file through the existing `CLAUDE.md` import and loads
  path-scoped rules from `.claude/rules/`. Antigravity CLI reads the root
  `AGENTS.md` and activates rules in `.agents/rules/` using their trigger.
  Both scoped Python rules point to the same engineering guide.
  [Codex project instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
  [Claude Code project rules](https://code.claude.com/docs/en/memory#organize-rules-with-clauderules),
  [Antigravity rules](https://antigravity.google/docs/rules/)

## Code layout and naming

- PEP 8 defines naming conventions for modules, functions, variables, constants,
  and classes. `reel` uses those conventions with names from the glossary.
  Ruff can enforce naming through its `N` rule family. The current selection in
  `pyproject.toml` does not include that family, so naming and ownership belong
  in review alongside the configured lint and type checks.
  [PEP 8 naming conventions](https://peps.python.org/pep-0008/#naming-conventions),
  [Ruff rule catalog](https://docs.astral.sh/ruff/rules/)

## Open-source implementations and engineering practice

- DVC 3.67.1 keeps options and result messages in its `repro` command module.
  `CmdRepro.run` delegates to `repo.reproduce`, which uses `plan_repro` to
  order stage evaluation. Each stage checks for changes before it runs. DVC's
  current unit tests exercise the planner with in-memory graphs. In `reel`,
  test eligibility with explicit recorded state and current fingerprints,
  and reevaluate downstream eligibility after upstream artifacts are promoted.
  [DVC command](https://raw.githubusercontent.com/treeverse/dvc/3.67.1/dvc/commands/repro.py),
  [DVC reproduction logic](https://github.com/treeverse/dvc/blob/3.67.1/dvc/repo/reproduce.py),
  [DVC stage execution](https://github.com/treeverse/dvc/blob/3.67.1/dvc/stage/__init__.py#L391-L418),
  [DVC planner tests](https://raw.githubusercontent.com/treeverse/dvc/main/tests/unit/repo/test_reproduce.py)
- pre-commit 4.5.0 dispatches the `run` subcommand to its command module.
  That module uses a function for filtering filenames by two patterns and a
  `Classifier` object that keeps a file list and cached type lookups together.
  Tests exercise each directly. In `reel`, use a function when explicit inputs
  suffice. A class can own state across operations or implement the existing
  agent adapter contract.
  Follow PEP 8 for the casing of modules, functions, variables, classes, and
  constants. Use names that identify the pipeline operation or value.
  [pre-commit dispatch](https://raw.githubusercontent.com/pre-commit/pre-commit/v4.5.0/pre_commit/main.py),
  [pre-commit hook runner](https://raw.githubusercontent.com/pre-commit/pre-commit/v4.5.0/pre_commit/commands/run.py),
  [pre-commit hook runner tests](https://raw.githubusercontent.com/pre-commit/pre-commit/v4.5.0/tests/commands/run_test.py),
  [PEP 8 naming conventions](https://peps.python.org/pep-0008/#prescriptive-naming-conventions)
- pip's maintainers distinguish CLI setup, user-facing commands, and reusable
  operations in their repository map. In pip 26.0.1, the registry holds help
  summaries and imports the implementation for the selected command. In
  `reel`, name modules for the decisions or effects they own. For startup work,
  check which imports actually execute on the measured command before deferring
  an import.
  [pip repository anatomy](https://pip.pypa.io/en/stable/development/architecture/anatomy/),
  [pip command registry](https://raw.githubusercontent.com/pypa/pip/26.0.1/src/pip/_internal/commands/__init__.py)
- In his architecture documentation post, Aleksey Kladov recommends a short
  code map with major responsibilities and explicit boundaries. Ryan Lopopolo
  describes using `AGENTS.md` as an index into versioned guidance and encoding
  repeated dependency violations in checks with actionable error messages. In
  `reel`, keep the rules linked from `AGENTS.md`, name the owner of each type of
  change, and connect boundaries to their ADRs.
  [Architecture documentation](https://matklad.github.io/2021/02/06/ARCHITECTURE.md.html),
  [OpenAI harness engineering](https://openai.com/index/harness-engineering/)
- Google's engineering practices ask reviewers to examine whether a change fits
  its design, whether its abstractions serve present needs, and whether tests
  catch behavior failures. Applied to `reel`, trace the changed behavior to its
  owning module, follow callers of new functions or classes, and check what
  happens to artifacts and state when execution or promotion fails.
  [Google's code review guide](https://google.github.io/eng-practices/review/reviewer/looking-for.html)
