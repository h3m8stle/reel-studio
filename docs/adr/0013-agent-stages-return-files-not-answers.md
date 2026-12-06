# Agent stages return files, not structured answers

The previous harness asked every agent run for a strict JSON answer besides the files
it wrote (`--json-schema` for Claude, `--output-schema` for Codex) and trusted a run only
when that answer validated. In `reel` an agent stage returns files only: the agent
writes its outputs into the stage's staging folder and, when it cannot go on, a
`BLOCKED.md` saying why. The harness reads the exit code and the log, runs the checks and
promotes. A run that exits cleanly but wrote nothing is caught by the checks as a
missing artifact. The three CLIs return structured output in different ways, so one
file-based contract is what all three adapters can meet (ADR-0010); a review's verdict is
a file with a schema that code validates, not a structured answer from the CLI.

## Consequences

Cross-review ([ADR-0017](0017-cross-review-blocks-until-no-open-defects.md)) returns
files with a schema in v1, under this contract. Calibrated rubrics, mandatory
cross-vendor review and the claims ledger stay in v3 as additions. When a stage is run
again after a rejection, its prompt points to the stage's previous output so the agent
edits it instead of starting over. Defects from a review reach the maker the same way a
rejection note does.
