# Run one stage per item

A pack can generate a text artifact such as `scene-list.yaml` and refer to it
by its artifact name. The file is an ordered YAML or JSON array. Each entry has
a unique `id` and a `data` object containing pack-defined fields.

```yaml
- id: intro
  data:
    narration: Why is the sky blue?
- id: scattering
  data:
    narration: Air scatters blue light more strongly than red light.
```

A `foreach` stage receives one item at a time. Declare its outputs once and
give a downstream stage access to a complete ordered collection.

```yaml
- id: render
  executor: command
  command: [python3, render.py]
  uses: [render.py]
  foreach:
    artifact: scene-list
    format: yaml
  produces:
    clip:
      path: clip.mp4
      media: true
- id: assemble
  executor: command
  command: [python3, assemble.py]
  uses: [assemble.py]
  needs_collections: [clip]
  produces:
    final:
      path: final.mp4
      media: true
```

`REEL_ITEM` is the path to a temporary JSON file containing the current
`{id, data}` object. `REEL_COLLECTIONS` maps artifact names to temporary
JSON manifests with `schema_version: 1` and an ordered `items` array of
`{id, path}` entries. Agent context has corresponding `item` and
`collections` fields. Use `needs` and `REEL_INPUTS` for ordinary artifacts.

The source must be a list of at most 1000 items in at most 1 MiB. YAML
anchors and aliases are rejected. Use a stable ID across edits and reordering.
Changing an item reruns that item. Reordering changes the order supplied to
downstream stages.

## Recover individual items

Failed attempts count against the item's retry limit. After fixing an external
cause that did not change its fingerprint, run
`reel tick VIDEO --retry-item 'render[scattering]'`. The same option explicitly
regenerates a modified text artifact outside a gate.

An `agent` stage can use `foreach` and `needs_collections` too. It reads its
item and collections from the paths in its prompt context, and, like any agent
stage, it may not change official artifacts. `reel` checks every item's
artifacts after the run: a text item an agent changed is restored and the run
fails, and a media item is made again by its own item.

Removing an item drops it from the collection and the gate's review. Its
directory stays, and its result is reused if the same ID returns with the
same fingerprint and artifact hashes. A returning item gets a fresh retry
budget. If its text artifact was edited while absent, restore it or use
`--retry-item` to regenerate it.
While a tick runs, `reel status` shows the recorded progress of each
`foreach` stage and says verification is deferred; after an interrupted tick
it names the item that was running.

## Review a collection

A gate attached to a `foreach` stage reviews the whole collection, in order,
under one revision, so a new order is reviewed again. Rejecting it reruns the
reviewed members one by one; an interrupted tick resumes with the ones left.
An agent item revises its own previous output with the note. A command can read
the note from the path in `REEL_REJECTION_NOTE_FILE` during a rejected item
attempt; make the output depend only on the item and inputs, because a lost
media item is made again without the note and keeps the approval only if its
bytes match. New videos using a `foreach` pipeline use state version 2.

## Upgrade an existing video

To extend a completed v1 video in place, first take a pre-upgrade channel
snapshot, including ignored files, and rehearse on a copy. Append the new
stages (including `foreach`) to the existing pipeline without replacing its
original stages or their inputs. Run `reel check`, then `reel upgrade VIDEO`.
The upgrade verifies the pinned G1 snapshot, the completed stages in their
original order, artifact hashes, and recorded gate approvals. It adds pending
stages and any new media ignore rules without running a stage or changing a
gate. Other v1 videos using the edited pipeline still need their own upgrade or
the original pipeline.

## Roll back an upgrade

Before starting new work with `reel tick VIDEO`, you can restore the original
pack and run `reel upgrade VIDEO --rollback` to restore the exact v1 state and
ignore file. This uses a local backup in the video's `.staging/` directory;
Git must ignore that directory and the backup files before an upgrade can start.
Rollback refuses to overwrite changes to `state.json` or `.gitignore`, including
manual edits made before the first tick. If the upgrade is interrupted, keep
that backup and retry the upgrade or restore the original pack and roll back.
Once work has started or either file has been edited, use the pre-upgrade channel
snapshot instead so state and artifacts stay together.

## Cross-review limitation

Cross-review does not cover items or collections yet: `reel check` rejects a
stage with `review:` or a review stage that declares `foreach` or
`needs_collections`.
