# Set up a channel

Use this guide to set up a real channel, manage its pack copies and decide
when a positioning change affects videos already in production.

## Initialize a channel and install packs

For a real channel, `reel init <directory>` creates a channel and a blank
`g1/positioning.yaml` draft before any packs are installed. Fill in the draft,
review it with `reel g1 show`, and approve its revision as in the
[demo](../README.md#run-the-demo-pipeline). The channel keeps its settings in
`channel.yaml` and its active positioning revision in `g1/active`.

Once positioning is approved, copy a bundled pack into the channel with
`reel pack add <pack>`, which writes `packs/<pack>/` and records its install
digest in `packs/.installed/<pack>`. Run `reel pack update <pack>` to bring in a
newer kit version and inspect the unified diff. If the kit is still at the
installed version, the command keeps local edits and exits successfully. When
the kit has a newer version and the channel copy has local edits, the command
warns and stops unless `--force` is passed. An existing channel can start by
creating the `g1/` directory and copying the
[blank draft](../src/reel/templates/positioning.yaml) to `g1/positioning.yaml`.
Keep detailed research notes in `g1/research.md`. Editing the draft leaves the
current approval active. `reel g1 show` reports both revisions. `reel new` records
the active approved revision in the new video's `state.json`. For v1, the approved
positioning revision is the source of channel identity. `channel.md` remains an
optional notes file and Reel does not read it for production.

## Switch a video to another G1 revision

`reel status VIDEO` shows the pinned G1 revision. Retries and rejections keep
that revision even if the channel has applied another. To switch one video to
a revision already approved for the same channel, run
`reel g1 switch VIDEO REVISION --return-to GATE`. You may omit `--return-to`
only before any video gate has been approved; Reel then selects the first
gate. The selected gate and those after it need fresh approval. Earlier
approvals and valid artifacts are unchanged; `reel tick` uses the new
positioning for any work it needs to run. The video state retains the previous
G1 pin and the approvals that were reopened.

## Review a tighter G1 boundary

When applying a G1 revision that tightens a mandatory boundary, confirm the
active baseline shown by `reel g1 show`:

```bash
reel g1 approve TARGET --by "Channel Owner" --tightens-boundary-from ACTIVE
reel g1 review
reel g1 review continue REVIEW_ID UNAFFECTED_VIDEO [OTHER_VIDEO ...]
reel g1 review hold REVIEW_ID AFFECTED_VIDEO
reel g1 switch AFFECTED_VIDEO TARGET --return-to GATE --review REVIEW_ID
```

Reel lists all videos that existed and had not been handed off, even if their
G3 was already approved. `reel status VIDEO` reports the boundary review ID and
whether the video is `pending` or `held`, without changing files. The line goes
away after you clear the video with `continue` or resolve the hold with the
explicit G1 switch above. Both statuses make `reel tick VIDEO` warn on stderr
before the first stage. Tick still runs to the next gate as usual; a boundary
review does not itself make stages stale. Pending and held videos still cannot
receive another approval or handoff. If the review record cannot be read, both
commands report an error.

Clearing a video keeps its pin and valid artifacts. A hold requires a recorded
G1 pin and a gate that can be reopened.
Use `--return-to g2` when the script needs changes or `--return-to g3` when
only the final needs changes. The switch saves the decision
and opens the selected gate for fresh approval. A batch saves each decision
separately; retry the same batch if a video was busy. Finish one tightening
review before opening another. A video moved out of the channel does not block
a later tightening. On return, an undecided video needs a decision in the
latest review and a held video still needs a switch against its target.
Reusing a name does not transfer review decisions between videos.
The target pin stays locked until the reopened gate is
approved. If another hold requires a new switch first, Reel uses the newer
target and reopens the earliest gate still required. Ordinary G1 applications
do not clear an open review.

## Hand off an approved final

Run `reel handoff VIDEO` after approving G3. The pipeline must declare `gate: g3`
on its final production stage with one media file. Reel verifies the current
G3 approval and the file's SHA-256 without rerunning checks. It records the
handoff in the video's `state.json`; repeating handoff for the same final does
not replace that receipt. Handoff does not upload or publish the file.

See [reviewing pipeline artifacts](gates.md#review-pipeline-artifacts) for
approving the final before handoff. If G3 is blocked because its approved
cross-review file no longer matches, [restore the original review file](gates.md#restore-an-approved-g3-review)
before retrying handoff.
