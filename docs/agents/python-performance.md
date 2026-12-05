# Python performance changes

Read this guide when optimizing runtime, CLI startup, hashing, or artifact
handling. See [the performance research notes](python-research.md#performance)
for measurement tools and `uv` environment guidance.

- Measure the affected workload before changing it. Pick a metric that matches
  the claim, such as CLI elapsed time, stages rerun, bytes read for hashing, or
  peak memory during artifact handling. Use subprocess timing for CLI startup
  and profile the representative Python path when the bottleneck is unclear.
  For startup work, check whether command-specific imports are on the measured
  path before moving them to command execution.
- Compare before and after on the same input, Python version, locked
  environment, and machine. Record the command, fixture path or creation
  steps, fixture size, cache state, repeat count, and results in the PR. Before
  each trial, restore the starting channel state and artifacts from the fixture.
  For a warm workload, prepare the same warmed state for each trial. Report the
  median and spread for repeated timings. Use a deterministic executor when
  measuring harness overhead and include real executor costs when the claim
  concerns end-to-end run time.
- Reuse work only when the relevant artifact, fingerprint, or check-result
  identity still matches the ADR. Keep correctness assertions for the optimized
  path and its invalidation case. Check CI with stable behavior or work counts
  where possible and keep wall-clock comparisons in reproducible measurements.
