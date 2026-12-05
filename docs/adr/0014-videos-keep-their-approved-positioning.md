# Videos keep their approved positioning

When production starts, the harness records the exact G1 (channel positioning)
revision the owner approved for the channel. Each agent stage in the video reads
its channel identity from that revision. A retry or rejection keeps the recorded
revision so a technical failure or editorial correction cannot silently change
the video's editorial context.

The owner can draft a replacement while the approved revision is in use.
Approving and applying the replacement makes it effective for new videos.
Switching a video in progress to another G1 revision requires the owner to
select the target revision explicitly and return to the affected gate. The
harness preserves past approval history and artifacts that remain valid.

If the replacement tightens a mandatory content boundary, the kit lists the
channel's videos that have yet to be handed off so the owner can clear or hold
them individually or in batch. A running stage can finish, but each pending
video pauses at its next gate or handoff until the owner decides. A script
revision returns to the script gate (G2). A change limited to the final runs its
checks and returns to the final gate (G3). Unaffected videos continue under
their original G1 revision.

This replaces the channel identity rule in
[ADR-0011](0011-stale-follows-the-stage-fingerprint.md). Channel identity remains
outside stage fingerprints so a G1 update never bulk-marks stages stale. A
tightened boundary triggers review at a gate, while stage fingerprints and checks
from ADR-0011 still govern staleness and which stages run again.

## Considered Options

- Picking up the latest channel identity on reject or retry, as ADR-0011
  originally specified: a technical retry or an unrelated editorial fix silently
  changed the channel identity mid-video, making reruns unpredictable.
- Including channel identity in every stage's fingerprint: editing a word in
  channel positioning would mark every agent stage of every video stale.
