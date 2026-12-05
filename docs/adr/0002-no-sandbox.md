# No sandbox

The previous harness ran every stage inside macOS Seatbelt with an egress proxy, a
read-only MCP fetch server and per-run agent homes, because it assumed agents and pack
tools could not be trusted. `reel` has one user, on their own machine, running packs
they wrote, so stages run as ordinary processes. This removes the largest source of
complexity (and most of the Format Pack conflicts recorded as GAP-09 to GAP-16 in the
previous `docs/SPEC-GAPS.md`) and lets packs use their own toolchains (Node,
Playwright, local voice models).

## Consequences

The harness no longer stops an agent from touching files it should not; guards are
limited to what is cheap and useful for one user, such as refusing approvals made from
inside a stage (ADR-0007).
