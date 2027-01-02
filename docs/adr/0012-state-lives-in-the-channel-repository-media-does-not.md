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

A stage that produces media normally declares all of its outputs as media. The
harness promotes a stage's outputs together, so this boundary lets it restore
missing media after a later stage has run while preserving the tracked text that
stage used. For example, a render stage reads the script from a separate stage.
The storyboard collector can declare an ignored media preview alongside its
tracked render list. Its gate already verifies and, when necessary, recollects
the whole promotion even after downstream work. Neither artifact can change
under the same approval, and the render list remains a text `foreach` source.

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

## Note (2026-12-06): state per item

A video made with a `foreach` stage (ADR-0009) uses `state.json` version 2. Each stage
record then also holds `items`, an attempt record per item ID (status, failures, error,
fingerprint, artifact hashes), and `active_items`, the IDs the stage last ran for, in
order. A video that has no `foreach` stage stays on version 1. A completed v1 video
can explicitly upgrade to v2 when its existing pipeline gains appended `foreach`
stages. Upgrade verifies the original stages and approvals and writes only state and
media ignore rules; it does not run stages. Before new stages run, restoring the original
pack and rolling back restores the previous state and ignore file from a local backup.

- Item artifacts live in `artifacts/<stage>/items/<id>/`. Text items are tracked; for a
  media stage `reel new` ignores `artifacts/<stage>/items/` like any other media.
- An item has its own promotion journal under `.staging/item-promotions/`, and the next
  tick recovers each before it reads the list. An item missing on a fresh clone runs
  again alone. If it is media, a gate on the stage keeps its approval when the new item
  has the same hash, because the gate's revision is over the item hashes.
- A collection gate records the IDs in its approved revision. Once a later stage has
  run, missing text from those items must be restored. An item absent from the approved
  revision can be made again. For an older v2 approval without a membership record,
  the harness preserves all recorded text items until the next approval.
- A returning ID gets a fresh retry budget when its membership is saved. A gated
  item with changed hashes stays out of the collection until its artifact is restored
  or the item runs again. Changed text requires an explicit retry.
- A text item changed outside a gate is neither trusted nor overwritten: the tick stops
  with the item named, and `reel tick --retry-item 'stage[item]'` makes it again.
- The agent guard of ADR-0002 snapshots `items/<id>/` too, so an agent cannot edit one
  item's output while it works on another or on a consumer (found while adding foreach,
  when the guard still listed only single artifacts). The listing is made when an agent
  run starts and not for command stages, because listing walks every item: listing it
  before each command run made a cold tick quadratic (500 scenes: 3.9 s of 14 s).
- `state.json` is saved twice per item attempt (marked running, then complete), so a
  cold tick rewrites it 2N times. At 1 000 scenes the file is about 0.4 MB and the saves
  take about 1 ms each: 2 s of a 15.6 s cold tick. Saving less often would give up
  recovery after an interruption, so it stays.
