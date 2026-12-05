# One agent interface with adapters for several CLIs

Agent stages call AI coding agents through their command-line tools on subscription
plans, never through pay-per-token API keys. The harness defines one interface for an
agent run, and v1 ships thin adapters for Claude Code, Codex and Antigravity; each
stage names the agent it uses. Conformance scenarios, a quota ledger and automatic
fallback between agents, which the previous harness had, are deferred to phase v4.
