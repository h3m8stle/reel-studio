# Store G1 approvals and pin the revision in video state

[ADR-0014](0014-videos-keep-their-approved-positioning.md) defines when a video
uses an approved positioning revision. For #32, keep the editable draft, approved
snapshot, and active revision separate so drafting and reviewing a replacement
can happen before a pack is installed and while videos use the current revision.

## Draft and revision

The draft lives at `g1/positioning.yaml`. Require nonblank values for the channel
goal, audience, niche, editorial angle, viewer promise, language, voice, and one
priority platform. Require at least one format (`short` or `long`), at least one
series with a name and repeatable structure, and at least two example topics.
Require editorial boundary lists for allowed, prohibited, and separate-review
topics. The allowed list must have an entry. The other two can be empty.

Require operating constraints and a research summary that records what was
reviewed and what remains uncertain. Accept documented operational unknowns and
small research samples. Require an explicit revenue dependency decision. When
the plan depends on revenue, require the monetization goal, official source,
date checked, and outstanding conditions. Report missing or invalid fields by
name and refuse approval until the dossier is valid.

The revision is the lowercase SHA-256 hex digest of the exact UTF-8 bytes of
`g1/positioning.yaml`. This includes the research summary in the approved dossier.
Detailed research notes in `g1/research.md` are outside the digest and may evolve
while the conclusions stay the same.

## Approval and video state

`reel g1 show` displays the validated draft and its full revision. The owner runs
`reel g1 approve <revision> --by <owner>` to approve and apply it. The approver
name records the owner's declaration. The command validates, hashes, and saves
the same bytes, and refuses a revision mismatch. Keep the G1 commands separate
from video gate commands so they work without a pack or video. Follow
[ADR-0007](0007-approvals-without-dev-tty.md) and refuse approval from inside a
stage started by Reel. The stage environment marker is advisory in the single-user
trust model of [ADR-0002](0002-no-sandbox.md).

Store the exact approved bytes in `g1/revisions/<revision>.yaml`. Store the
approval in `g1/approvals/<revision>.json` with `revision`, `approved_by`, and
`approved_at` with a UTC offset of zero (`Z` or `+00:00`). Save the snapshot and
approval before atomically replacing `g1/active`. Reel owns this file. Keeping the
active record outside `channel.yaml` preserves settings saved by an editor
during approval. Keep earlier snapshots and approvals. Repeating the same
approval reuses its original record.

An application that tightens a mandatory boundary records the newly active
revision and the existing unhanded videos in one replacement of `g1/active`.
An ordinary application preserves that boundary review, and a second tightening
cannot replace it until its present videos have been cleared or reopened at
their affected gate. Reel also reads the original hash-only pointer for channels
that have not recorded a boundary review.

A video's name can be reused after archival. Match review membership by the
video ID saved at creation, not by name. Assign older videos an ID under their
video lock before first enrollment. For absent videos, retain the last cohort
they joined. Each decision records both the review in which it was made and
the cohort it covers. A restored video with an unanswered review or hold must
resolve it against the latest tightening; a prior clearance covers only the
cohort it settled. No decision or handoff transfers to a same-name replacement.

`reel new` verifies the active revision's approval and the snapshot's digest and
schema, then pins the revision active when the video directory is published.
Failure leaves no video directory. Keep `schema_version: 1` because the new
reader can load existing state without a migration. Treat a missing field as
an unrecorded revision for pre-G1 videos. The current writer always records a
revision for new videos.
