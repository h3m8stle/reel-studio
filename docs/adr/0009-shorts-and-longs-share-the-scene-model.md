# Shorts and Longs share one scene model

A Long is assembled from scenes, and a Short is made the same way with fewer scenes.
Pack pipelines share one shape: write the script and scene list, gate it, make each
scene, assemble, check, gate the final. Packs therefore produce scenes rather than a
whole video in one agent run. This costs a one-time conversion of each existing kit,
which today renders a whole Short in one agent session, but lets a failed scene be
redone alone and lets a Long reuse the Short's machinery. Making a Short and a Long
from the same topic is a later extension (phase v2).

## Note (2026-12-05)

Packs for narrated videos share this shape. A pack may declare more stages and gates
around it: `science-shorts` adds `sources`, `voice`, `plan` and a `style` stage with its
own gate before the scenes. The frame of a video (9:16 or 16:9) is a pack parameter, not
part of the shape, though a pack's renderer has to support it. The core only commits to a
graph of stages and artifacts; scenes are a convention of such packs, and a pack that
makes a seven-second loop or a rendered ad need not use them.

## Note (2026-12-06): how a stage runs once per scene

A stage declares `foreach: {artifact, format}` to run once per item of a list that an
ordinary text stage made. The list is ordered; each item has a unique `id` and the `data`
the pack defines, and the pack decides what a scene holds. Each item is fingerprinted,
retried, checked, promoted and recovered on its own (ADR-0011, ADR-0012), and keeps its
artifacts under `artifacts/<stage>/items/<id>/`. A later stage that declares
`needs_collections` receives the members in list order, and only when every one is
complete, current and approved.

Rules that follow from the scene model:

- Reordering the list changes the order a consumer is given and nothing else, so only the
  assembling stage runs again. Changing one scene runs that scene and the stages that
  consume its collection.
- A scene removed from the list leaves the collection and the gate's review. Its
  directory stays, and its result is reused only if the ID returns with the same
  fingerprint and hashes.
- Agent stages run per item too and are guarded like any agent stage. The guard covers
  `items/<id>/` of every foreach stage, not only single artifacts. Text items an agent
  changed are restored from the guard's copy; media items are made again, one item at
  a time.
- The gated stage and reviewer judge a single artifact and cannot use `foreach`. A
  final assembly stage with a video review can consume scene collections. The reviewer
  reads extracted evidence and can target one scene for repair (ADR-0017).

The PR timing runs used a deterministic `sh` executor and timed `reel tick` in-process
on a pack with a gated foreach stage and a collection consumer. Results are medians
of three runs, with five runs for warm tick.

| Scenes | Cold tick | Warm tick | One scene edited | Assemble after approve |
| -----: | --------: | --------: | ---------------: | ---------------------: |
|      2 |     41 ms |      3 ms |            28 ms |                  20 ms |
|     50 |    702 ms |     21 ms |            59 ms |                  73 ms |
|    200 |   2.59 s  |     77 ms |           153 ms |                 226 ms |

### Artifact guard timing

The artifact guard walks the known artifacts for an agent run because the agent
could edit another item's outputs. Command stages use trusted pack code, so the
guard no longer enumerates known artifacts when starting a command.

To compare this change, check out the parent of `e5372cf` and `e5372cf` with the same
locked environment. For each trial, initialize a fresh channel with an approved
G1 and create a video with three stages:

1. Write a YAML list of 200 items with fixed IDs and data using `sh` and `cp`.
2. Use a gated `foreach` command to copy `"$REEL_ITEM"` to `"$REEL_STAGING/clip.txt"`.
3. Assemble a text file by concatenating the ordered `clip` entries in the collection
   manifest.

Time the first `tick` through Click's `CliRunner`, approve the collection and run
`tick` to assemble it, then time another `tick` against the completed video.
Repeat three times on fresh channels. The cold tick rendered 200 items on each run
and the warm tick rendered zero on both revisions.

| Revision | Cold median (range) | Warm median (range) |
| --- | ---: | ---: |
| Parent of `e5372cf` | 3,659 ms (3,609–3,960 ms) | 89.5 ms (88.5–89.6 ms) |
| `e5372cf` | 3,585 ms (3,542–4,045 ms) | 95.9 ms (90.3–117.4 ms) |

These measurements used Python 3.12.14 on macOS arm64. The cold ranges overlap.
The work-count regression test verifies that command stages do zero guard listings.
