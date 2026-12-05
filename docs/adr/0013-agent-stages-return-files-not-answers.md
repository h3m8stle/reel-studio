# Agent stages return files, not structured answers

The previous harness asked every agent run for a strict JSON answer besides the files
it wrote (`--json-schema` for Claude, `--output-schema` for Codex) and trusted a run only
when that answer validated. In `reel` an agent stage returns files only: the agent
writes its outputs into the stage's staging folder and, when it cannot go on, a
`BLOCKED.md` saying why. The harness reads the exit code and the log, runs the checks and
promotes. A run that exits cleanly but wrote nothing is caught by the checks as a
missing artifact. The three CLIs return structured output in different ways, and v1 has
no review that needs it, so one file-based contract is what all three adapters can meet
(ADR-0010).

## Consequences

Structured answers come back with `ai_review` in phase v3, as an addition to this
contract rather than a replacement. When a stage is run again after a rejection, its
prompt points to the stage's previous output so the agent edits it instead of
starting over.
