# State and text artifacts live in the channel repository, media does not

Each video keeps its `state.json`, `video.yaml` and its text artifacts (sources, script,
scene list, scene code) in the channel repository, so history shows exactly what was
approved. Media (voice, final video) and the staging folders are ignored by git; a pack
marks an artifact `media: true` and `reel new` writes the video's `.gitignore` from
those marks. `state.json` still records the hash of every media artifact. On a fresh
clone the media is missing: `reel status` reports it as missing and the stage that makes
it runs again instead of failing. Only `command` stages may make media, and an `agent`
stage may take only text artifacts as inputs (`reel check` rejects a pipeline where an
agent stage needs a `media: true` artifact). So a fresh clone, or media made again with a
different hash, reruns `command` stages but never sends an agent off to redo work.

A stage that produces media declares all of its outputs as media. The harness
promotes a stage's outputs together, so this boundary lets it restore missing media
after a later stage has run while preserving the tracked text that stage used.
For example, a render stage reads the script from a separate stage.

## Considered Options

- Commit everything: media of a Long runs to hundreds of megabytes per video and would
  bloat every channel repository.
- Keep state outside the channel, as the previous harness did under `.reel/`: a clone
  would lose which scripts were approved, and a video would no longer be tied to the
  pack copy that made it (ADR-0008).
- Allow a stage to mix media and text outputs. Recovery would then need to verify
  that regenerated text matches the retained artifacts before promoting the outputs
  together.

## Consequences

Regenerated media can have a different hash, for example when a voice model is
nondeterministic. A gate that reviews the changed artifact requires approval of the
new review revision. Downstream stages that consume changed media run again under
[ADR-0011](0011-stale-follows-the-stage-fingerprint.md). Once a downstream stage
completes, its gate keeps its approval if its own review revision still matches.

The owner commits `state.json`. A stage recorded as `running` in a clone is treated
as interrupted and starts again. A later phase that lets an agent review a video
will need to revisit the rule that agent stages take only text.
