# Python engineering rules

Apply these rules within the issue's scope. Check the relevant
[domain decisions](domain.md) before changing a pipeline contract. For
performance work, also read [Python performance changes](python-performance.md).

## CLI and harness boundaries

- Keep Click callbacks focused on arguments, options, dispatch, and user-facing
  messages and exit codes. Call harness functions with typed Python values.
  Keep Click's context and exceptions at the CLI boundary.
- Put pipeline decisions in the harness. Use plain functions for decisions such
  as readiness and staleness when their inputs can be passed as values. Keep
  pack-specific stages, prompts, and rendering choices in the pack. See
  [ADR-0009](../adr/0009-shorts-and-longs-share-the-scene-model.md).
- Validate external data when it enters the harness. Load channel YAML with
  `yaml.safe_load` or a `yaml.SafeLoader` subclass, then validate the result
  with the model or schema that owns the contract. Keep path resolution and
  other I/O explicit at their call sites. Preserve supported inputs and choose
  coercion deliberately per field.
- Use the existing function or type that owns a decision. Add a seam at a real
  I/O or variation boundary, where a caller needs to substitute behavior. Keep
  agent-specific subprocess details in the adapters behind the common interface
  from [ADR-0010](../adr/0010-one-agent-interface-with-several-adapters.md).

## Security boundaries

Follow the single-user trust model in [ADR-0002](../adr/0002-no-sandbox.md)
(no OS sandbox) while enforcing cheap, deterministic guards at every boundary:

- **Path and symlink containment.** Every harness-managed path or identifier
  resolved under a channel, pack, video, or staging directory (YAML `uses` and
  `produces`, plus pack, pipeline, and video names from YAML or the CLI) must
  be relative, free of `..` traversal and control characters, and resolve
  inside its containing directory so symlinks cannot escape. User-chosen
  external CLI paths (such as the target directory for `reel init` or the
  source file for `reel new --brief`) may be absolute or outside the channel;
  resolve them explicitly at the CLI boundary and pass them after `--` to any
  external tool.
- **Subprocess and flag injection.** Always pass `list[str]` with `shell=False`
  to `subprocess` APIs, and insert `--` before user-supplied names or paths
  when invoking external tools (for example, `git init -- <dir>`).
- **Safe deserialization.** Only load YAML with `yaml.safe_load` or a
  `yaml.SafeLoader` subclass, and validate parsed data strictly
  (`extra="forbid"` on Pydantic models, or the owning JSON Schema).
- **Secrets and log hygiene.** Never commit secrets, and never dump
  `os.environ` into `state.json`, artifacts, or error logs.
- **Gate integrity.** Enforce an explicit environment marker on running stage
  subprocesses so `reel approve` and `reel reject` refuse invocations from
  inside a running stage. See
  [ADR-0007](../adr/0007-approvals-without-dev-tty.md).

## Where code belongs

Use these paths relative to the repository root:

```text
src/reel/
├── __init__.py                    # Package metadata
├── cli.py                         # Click commands, options, output, and exit codes
├── <responsibility>.py            # One module per harness responsibility
└── packs/                         # Bundled packs
    └── <pack>/                    # One directory per pack
        ├── pack.yaml              # Bundled pack declaration
        └── …                      # Prompts, schemas, and tools for this pack
tests/
├── test_cli.py                    # CLI contract tests
├── test_<responsibility>.py       # Unit/integration tests per responsibility
└── test_package.py                # Package metadata
```

1. **Existing file.** Trace the command or stage to its owner and extend that
   file for the same responsibility. CLI options and output stay in
   `src/reel/cli.py`; harness decisions belong in the module that owns that
   domain concept.
2. **New file.** Give a distinct responsibility a named module at
   `src/reel/<responsibility>.py` and put its unit tests in
   `tests/test_<responsibility>.py`. For example, use `src/reel/fingerprint.py`
   and `tests/test_fingerprint.py` when fingerprint policy needs its own
   module.
3. **New folder.** Keep one Python module as one file. Add a package at
   `src/reel/<responsibility>/` with `__init__.py` when the current issue
   needs multiple related Python modules under that owner. Put a bundled
   pack's declaration, prompts, and tools together under
   `src/reel/packs/<pack>/`.

## Functions, variables, and classes

- Use a function for an operation that works on explicit inputs and needs no
  object state. Name it for what it does, such as `compute_stage_fingerprint`.
  Extract logic when the function names a domain operation, isolates I/O, or
  removes meaningful duplication. Keep one-line forwarding code at the call
  site unless it is part of a public interface or an adapter.
- Use the narrowest scope for variables. Name values by role and units where
  relevant, such as `staging_dir`, `artifact_hash`, and `timeout_seconds`.
  Follow PEP 8 naming (`snake_case` for functions, variables, and modules;
  `UPPER_CASE` for module constants; `CapWords` for classes), enforced by Ruff
  `N`.
- Use a `CapWords` class when it owns state and behavior, groups a domain
  value with invariants, or implements an actual adapter contract. Prefer a
  dataclass for an internal record and Pydantic where external data needs
  Pydantic's validation. Reuse existing types and interfaces.

## Stage execution and recovery

- Keep stage evaluation order and eligibility decisions separate from starting
  executors. Pass the recorded state and current fingerprints into the
  eligibility decision. Evaluate downstream stages against current state after
  upstream artifacts are promoted. Test eligibility directly without spawning
  an agent or writing artifacts.
- Run executors in staging. Inspect their results and run blocking checks before
  promoting artifacts. Preserve the previous official artifacts if execution or
  a check fails. If changing promotion or state writes, account for interruption
  partway through and test that retry can recover without trusting partial
  output. See [ADR-0012](../adr/0012-state-lives-in-the-channel-repository-media-does-not.md)
  and [ADR-0013](../adr/0013-agent-stages-return-files-not-answers.md).
- Capture the stage fingerprint before execution. For staleness and reuse, follow
  [ADR-0011](../adr/0011-stale-follows-the-stage-fingerprint.md) for inputs,
  per-item scope, and check-result identity. Test the case where a stage reruns
  and produces the same artifact hashes when changing downstream invalidation.
- Give subprocesses an explicit working directory and capture enough failure
  context to identify the stage and cause. Use an argument list for commands
  assembled by the harness. Keep any shell behavior required by the command
  contract at the executor boundary.

## Tests and maintenance

- Verify changes to a command through the Click entry point with
  `CliRunner.invoke`. Assert the exit code and the output or filesystem effects
  that form the command's contract. Put channel and video fixtures under
  `tmp_path`. Give xdist workers independent mutable fixtures.
- Test pure rules directly when this makes edge cases easier to cover. Use real
  temporary files for artifact and state behavior. Fake external executors at
  the process or adapter boundary so tests exercise the harness without invoking
  paid agents or renderers.
- Type values passed into the harness and narrow external inputs at the
  boundary before using them. Import `yaml` and `jsonschema` normally using the
  installed dev type stubs (`types-PyYAML`, `types-jsonschema`) rather than
  bypassing `mypy` with `import_module` or `Any`. `mypy` checks `src/` in strict
  mode; Ruff enforces lint, naming (`N`), pytest style (`PT`), and security
  (`S`) rules configured in `pyproject.toml`. See
  [CONTRIBUTING.md](../../CONTRIBUTING.md) for checks.

## Design check before review

1. Trace the changed behavior from the CLI or stage entry point to its owner.
   For each new module, name the responsibility it owns and explain why an
   existing module cannot own it. Record that choice in the PR.
2. Follow the callers of each new function or class. Check that its state and
   side effects are visible at the right boundary. Keep indirection when it
   serves a current caller, a supported variation, or an I/O boundary.
3. Check that names carry the domain meaning and tests exercise the behavior.
   For changes to stage execution or promotion, trace both successful and
   failed execution and verify the visible effects on artifacts and state.

Ruff and `mypy` automate lint, naming, pytest style, security, and type checks.
Review the choices above in the diff.

See the [research notes](python-research.md) for the tool behavior behind these
rules.
