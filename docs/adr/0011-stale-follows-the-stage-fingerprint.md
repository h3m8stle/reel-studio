# Stale follows each stage's fingerprint, not a pack hash

A stage records a fingerprint when it runs: the hashes of its input artifacts, its
definition (the stage declaration, the contents of the files it lists under `uses`, and
the video parameters it reads) and the agent and model chosen for it. When the
fingerprint differs from the recorded one, the stage and everything after it is stale;
a `foreach` stage tracks each item on its own. There is no hash of the whole pack:
editing the scene prompt makes only the scene stage and what follows stale, and
changing the Long pipeline leaves Shorts alone. A hash of the pack folder exists only so
that `reel pack update` can warn that the channel edited its copy.

The fingerprint is taken before the stage runs, so an input edited while the stage is
running is seen as a change at the next tick instead of being recorded as handled. When a
stage runs again and makes artifacts with the same hashes, the stages after it keep their
fingerprints and nothing after it becomes stale.

Checks are not part of the fingerprint: changing a check never makes a stage stale. A
check result is kept against the artifact hash and the check's own definition hash, so
`reel approve` runs again, on the artifacts being approved, exactly the blocking checks
whose result is no longer current.

The channel identity (`channel.md`) is given to every agent stage but is not part of the
fingerprint either: editing it shapes the videos made afterwards, and a video already in
progress picks it up only when the owner rejects or retries a stage. Otherwise fixing a
word in `channel.md` would redo every agent stage of every video.

## Considered Options

- One hash for the whole pack, as the PRD first sketched: any edit anywhere in a pack
  would make every video of the channel stale, even those made with another pipeline.
- Hashing prompts only, as the previous harness hashed prompts, schemas and rubrics:
  it could not see helper tools or renderer files, which here change the result too.

## Consequences

Pack authors must list in `uses` every file a stage depends on; a forgotten file means a
change goes unnoticed; `reel check` fails when a file named in `uses` does not exist.
The state file carries a `schema_version` and records a fingerprint per stage and per
item, so changing this later means migrating the state of every video.
