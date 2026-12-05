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

## Considered Options

- Commit everything: media of a Long runs to hundreds of megabytes per video and would
  bloat every channel repository.
- Keep state outside the channel, as the previous harness did under `.reel/`: a clone
  would lose which scripts were approved, and a video would no longer be tied to the
  pack copy that made it (ADR-0008).

## Consequences

Making the same media again may not give the same hash (a voice model may not be
deterministic), which voids the approval of the gate after it. `reel` never commits for
the owner, so a `state.json` committed while a run is half done is harmless: a stage found
`running` is treated as interrupted and starts again. The rule that agent stages take
only text will have to be revisited if a later phase lets an agent review a video (v3).
