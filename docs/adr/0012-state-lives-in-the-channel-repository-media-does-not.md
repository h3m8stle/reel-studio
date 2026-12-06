# State and text artifacts live in the channel repository, media does not

Each video keeps its `state.json`, `video.yaml` and its text artifacts (sources, script,
scene list, scene code) in the channel repository, so history shows exactly what was
approved. Media (voice, final video) and the staging folders are ignored by git; a pack
marks an artifact `media: true` and `reel new` writes the video's `.gitignore` from
those marks. `state.json` still records the hash of every media artifact. On a fresh
clone the media is missing: `reel status` reports it as missing and the stage that makes
it runs again instead of failing. Only `command` stages may make media. An `agent` stage
may take only text artifacts as inputs, with one exception: a review stage
([ADR-0017](0017-cross-review-blocks-until-no-open-defects.md)) may read `media: true`
artifacts read-only and writes only text. `reel check` rejects any other agent stage that
needs a `media: true` artifact. A fresh clone, or media made again with a different hash,
reruns `command` stages and never sends an agent to make media; a review stage that read
that media is stale and reviews again.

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
- Let any agent stage read media: it reopens agents running on media with no reason
  beyond review, and the `reel check` rule above would lose its meaning.
- Commit the contact sheet a review reads: images in git are what the first option
  rejected. The sheet is a `media: true` artifact made by a `command` stage, which is
  deterministic, so a fresh clone usually gets the same hash and the review does not
  run again.

## Consequences

Regenerated media can have a different hash, for example when a voice model is
nondeterministic. A gate that reviews the changed artifact requires approval of the
new review revision. Downstream stages that consume changed media run again under
[ADR-0011](0011-stale-follows-the-stage-fingerprint.md). Once a downstream stage
completes, its gate keeps its approval if its own review revision still matches.

The owner commits `state.json`. A stage recorded as `running` in a clone is treated
as interrupted and starts again.

[ADR-0017](0017-cross-review-blocks-until-no-open-defects.md) is the revisit of the rule
that agent stages take only text. It allows review stages to read media and no other
agent stage. Regenerated media with a new hash makes the G3 review run again; this costs
one agent run on a fresh clone, and the G3 approval is void in that case already.
