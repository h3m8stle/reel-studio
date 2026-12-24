# Cross-review by another agent blocks a gate until no blocking defect is open

Before the owner reaches G2 (script) and G3 (finished video), a second agent reviews what
the first one made. The owner stays the last gate, and the original design's warning that
an AI verdict standing alone is weak still holds: the reviewer writes defects, code counts
them, and only code decides whether the review is clear. This is v1 work. Calibrated
rubrics, a mandatory different-vendor reviewer and the claims ledger stay in v3.

## Where the review sits

A gate belongs to the stage that makes the reviewed artifact, and `run_pipeline` stops at
the first waiting gate, so a reviewer cannot be an ordinary stage after it: the owner
would see the gate before the review ran, and defects fed back through `needs` would be a
cycle, which the pipeline rejects. The reviewer is therefore its own stage declaration,
with its own agent, model, prompt, rubric and fingerprint, attached to the gated stage
with `review: <stage>`. The gate opens only when the gated stage is complete and its review
is clear. Video review takes an ordered list (`[extract, judge]`) so a `command` stage
can prepare what the judge reads before the gate.

The reviewer's agent or model must differ from the maker's, not necessarily the vendor.
With only the Codex adapter installed this means a different model; `reel check` compares
the (agent, model) pair, and `model` is always explicit. `reel check` also rejects a
review without a rubric, and a review whose `needs` include a log or a `BLOCKED.md`.

## Independence

Each review run is a fresh agent process in a fresh scratch directory. It receives copies
of the artifacts in its `needs`, the brief, the channel identity and the rubric, never the
maker's log, its `BLOCKED.md` or its reasoning. After the run the harness compares the
hashes of the official artifacts, and a changed hash fails the run, so a reviewer cannot
edit the product to pass it. The pack writes the rubric and lists it in `uses`, so it is
part of the reviewer's fingerprint; a channel changes it by editing its pack copy
(ADR-0008). The owner's rejection note outranks the rubric when both are given.

The limit under [ADR-0002](0002-no-sandbox.md): isolation is by what the harness passes
and verifies, not by what the agent could read on disk. A prompt injection planted in a
source or script is caught only by the owner at the gate.

From the second round the reviewer is also given its own previous defects and marks each
`resolved` or `open`; it may add new defects only at blocker severity. Judging from
scratch every round would let two defects take turns failing and burn the budget.
For the narrow video scene-mapping exception, see the video evidence rules below.

## The review file

The reviewer writes a file with a schema (ADR-0013). Each defect has a code, a location, an
excerpt, a suggestion and, for video, a `target`: the stage, and the `foreach` item, that
must make it again. The schema has no field for a verdict; code computes it. The rubric
fixes the severity of every defect code (`blocker`, `major`, `minor`) and the reviewer may
raise a severity, never lower it. Blocker and major defects block; minor ones are shown by
`reel gate show` and are not sent back. A text excerpt for an open defect must occur, after
whitespace is normalised, in one of the maker's outputs that the reviewer reads. Other
inputs are references for checking, not valid excerpt sources. A video defect must point
at a tile or timestamp of the contact sheet or a span of the narration; a defect that
does not is an invalid file. An item the reviewer cannot judge is recorded with its
reason and goes straight to the owner. The rubric does not declare optional items, so
unknown item codes also go to the owner, even when the code matches a defect code.

## The loop and its limits

While a blocking defect is open, the gated stage does not become reviewable by the owner
and the stage named by each defect's `target` runs again with the defects in its prompt,
the way a rejection note reaches it (ADR-0013). Commands do not read prompts: `command`
stages named as targets receive the defect list as a file in their inputs.

A round is one run of the maker caused by a review, so there are at most four reruns and
five reviews. `cross_review.rounds` counts them. It is separate from `failures` and
`max_retries`, which keep counting runs that crash or fail a check, and from the gate's
`review_round`, which counts the owner's rejections and is part of the review revision.
A second counter caps all agent runs of a gate cycle, retries included, at twelve: the
worst case without it is 27. Both reset only on an owner action. Whichever cap trips is
named by `reel status` and `reel gate show`. The loop also stops when a maker run
produces the same review as the one that triggered it (`no_progress`): the defects were
sent back once and nothing changed.

Five rounds instead of three: with the severity rules and the carried defects above the
loop converges, and the extra rounds fix defects that three would pass to the owner; the
twelve-run cap bounds the cost on a subscription plan. The values are defaults, to be
tuned on real Shorts. Making them settings in `channel.yaml` changes a channel file
format and needs the owner's approval in the implementation ticket.

When a limit trips, the gate opens as `waiting` with the open defects and the reason
(`round_cap`, `run_cap`, `no_progress`, `cannot_judge`, `reviewer_failed`, `repair_failed`).
No new video status is added. The owner either rejects with a note, which resets the loop, or runs
`reel approve --accept-defects --reason "..."`, which records the accepted defects, each
keyed by code and excerpt (plus location and target for video), against the revision
approved. On a later revision the same
defect is shown as accepted by the owner and costs no round. Blockers can be accepted: the
owner is the last gate and the reason is kept in `state.json`. A running stage cannot call
`reel approve` or `reel reject` (ADR-0007) and the same guard covers `--accept-defects`.

An exhausted text repair is an exception: the retained draft is the one the reviewer
asked the writer to fix, not a successfully promoted repair. G2 keeps its revision for
rejection but refuses approval even with `--accept-defects`. The reviewer’s original
blockers and the writer’s last error remain visible. Changing the writer's inputs or
raising retries can permit another attempt, never beyond the agent run cap.

A reviewer that crashes, times out or writes an invalid file has failed a run: it counts
towards `failures`, is never a pass, and nothing is promoted. When its retries are used
up the gate is `waiting` with `reviewer_failed`, approvable only with `--accept-defects`.
`blocked` keeps its meaning of artifacts that cannot be read.

## Fingerprints and stale

The reviewer's fingerprint holds the hashes of the artifacts it reads, its rubric, agent
and model (ADR-0011). Defects given back to the maker are not part of the maker's
fingerprint, as a rejection note is not. When the maker runs again with a new hash the
reviewer is stale and reviews again; with an unchanged hash it stays current, and the
`no_progress` rule above ends the loop instead of repeating it. Only the review stage
and what depends on it run again when its rubric, agent or model change.

An approved gate freezes its review. Editing a rubric after G2 is approved does not make
the reviewer stale, because that would make every later gate unreachable. This is an
exception to the rule in ADR-0011 that a stale stage makes everything after it stale.
`reel check` rejects a later stage that needs a review artifact, so the exception cannot
spread. The review revision is built from the artifact hashes, the round, and, only when
the gate has a reviewer, the hash of the review file and the accepted defects. Changing
the revision of every gate would void every existing approval on upgrade.

`GateState` gains an optional `cross_review` record (rounds, runs, the review that
triggered the last rerun, the escalation reason and the accepted defects). It is
optional, so `schema_version` stays 1. The reviewer's own progress lives in its
`StageState`. A second reviewer or a calibrated rubric later needs no migration: the
gate is clear when all its reviewers are.

## Reviewing video

Under [ADR-0012](0012-state-lives-in-the-channel-repository-media-does-not.md) a review
stage may read `media: true` artifacts and writes only text; no other agent stage may.
It does not read the final video. A `command` stage makes a contact sheet (3×3 tiles, a
timestamp burned into each, about one frame every two seconds), a narration transcript
with times (for synthesized voices this is the script with timings) and the subtitle text.
These are artifacts made by a `command` stage, not by an agent, and the reviewer's `needs`
name only them. The sheet is `media: true` and not committed; on a fresh clone it is made
again and usually has the same hash.

Reading images is a capability of an agent adapter, and `reel check` rejects a video
review whose adapter lacks it. The Claude Code and Codex CLIs document reading local images
in a non-interactive run; Antigravity's headless documentation does not mention it, so it
is not used for video review until it passes a capability probe on the installed version.
A defect routes to the stage or scene named by its `target`, never to an agent making
media. A media artifact that changes hash makes the review run again, including after a
clone; the approval of G3 is void in that case already.

### Video review declarations and evidence

- Attach `review: [extract, judge]` to the command that produces the final and owns
  G3. `extract` depends on the final and emits a `media: true` directory. `judge`
  declares that directory as its sole `needs` entry. It also receives the same brief,
  channel identity and rubric as a text reviewer. Scalar `review: judge` continues
  to select a text review.
- The pack's extraction command can call
  `reel.video_evidence.extract_evidence(final, narration, subtitles, destination)`.
  Pass the final from `REEL_INPUTS` and a new destination under `REEL_STAGING`.
  Narration is a UTF-8 JSON array of `{start_ms, end_ms, text}` cues and subtitles are
  UTF-8 SRT. The command writes `index.json`, `narration.json`, `subtitles.srt` and
  numbered PNG contact sheets. Each sheet has three rows and columns, with roughly
  one sample every two seconds starting at the first decoded picture on the final
  timeline, and a timestamp printed below each populated tile. An empty opening on the
  MP4 movie timeline, an audio-only lead-in, and an undecodable opening packet do not
  supply earlier picture evidence.
  Extraction fails if it cannot establish the first decoded picture's timestamp or
  if a picture format change resets sampling.
  For scene repairs, the pack also passes `scene_spans` derived from the assembled
  visual timeline, not from captions. Each span gives `start_ms`, `end_ms` and
  `target` (a stage and item). The index binds these spans to the final's digest.
  The science pack compares the final's decoded pictures and presentation times
  with the ordered scene clips before supplying spans. If a manual edit prevents
  that verification, it still extracts fresh evidence but omits the scene map.
- A video reviewer's `rubric.targets` lists the stage IDs allowed to receive repairs.
  A defect's `target` is one of these IDs, with `[item-id]` required for a foreach
  stage. Targets can include the final maker and stages it depends on. Stages whose
  outputs also determine a preceding gate's approval are ineligible, except
  for the ungated drawing directly collected by an opt-in `storyboard` gate.
  In that case, scheduling the repair archives the storyboard approval in
  the same state update. The selected drawings may run again, but rendering
  waits for the owner to approve the newly collected revision. Other gates
  still protect their inputs. Each target receives only its own blocking defects.
  When scene spans are supplied or a foreach repair target is declared, a frame
  defect must target the unique scene span covering the sampled timestamp (start
  inclusive, end exclusive), not an entire stage. If that scene cannot be
  determined, report the required rubric item as `cannot_judge`; the harness rejects
  guesses instead of running a repair. Item repairs always need an indexed frame
  anchor, even without a scene map. Narration and subtitle cues can anchor repairs
  only to permitted whole stages.
  If the reviewer reports the required `visual-review` item as `cannot_judge` and
  the current evidence lacks a unique scene for a previously verified item
  defect's timestamp, the reviewer may repeat that defect unchanged and open or
  omit it. The harness retains the prior defect as unresolved history in the
  promoted review, with the prior review hash and the revision digest of its
  final/evidence pair. This is a reference, not a copy of the previous pixels or
  a finding against the new revision. It cannot dispatch a repair or enter the
  list of accepted defect identities. This also applies to open minor defects
  from a clear review while the owner has not yet decided. Such a review
  provides historical evidence but does not start a repair round. A `resolved` claim
  alongside `cannot_judge` cannot settle the same unmapped defect. A failed
  reviewer or a rubric change cannot waive history; only an owner decision ends
  the cycle. If the prior video review cannot be verified, restore the promoted
  bytes before dispatching another review instead of starting afresh. A waiver
  for changed media does not waive verification of that promoted review at
  approval; rejection remains available.
  Validation of new defects and all other previous defects is unchanged.
- Visual locations are `tile:SHEET:TILE` (one-based, row-major) or `time:MM:SS.mmm`.
  The excerpt quotes the corresponding timestamp from the index. Both visual forms
  identify the same defect when they refer to the same frame. Text locations are
  `narration:START-END` or `subtitle:START-END` in milliseconds. The excerpt quotes
  text from that cue. Resolved defects retain their previous anchor if it no longer
  exists in the evidence.
- G3 records the hashes of the final and extracted evidence. A clone rebuilds both
  through their command stages and keeps the approval if the hashes match. If either
  changes, G3 requires a new review and approval, even if the new verdict is identical.
  If a repair hits the run cap or exhausts its own retries before any promotion, the
  owner can explicitly accept the still-matching reviewed revision. If the repair
  promoted anything without a successful review, or the media no longer matches, the
  gate only allows rejection. This includes evidence extraction exhausting its
  retries after a repair was promoted. Rejecting starts a fresh cycle and restores
  retries on the pending repair path, including extraction. `tick --retry-item`
  blocked by a stopped repair reports that it did not retry the item and asks the
  owner to reject before ticking again.
  Before a saved repair runs, including on `tick --retry-item`, its target must
  still match the evidence and both the final and evidence must match the reviewed
  revision. Missing or changed proof stops the repair without replacing the final.
  Reject G3 with a note to start a new cycle. Downstream stages that receive no
  repair instructions can still resume after a repair changes the media.
  The promoted review file stays bound to the media it judged. If the owner waives a
  failed review of other media, the waiver records the reason without carrying over
  defects from the earlier review.

### Checking visual meaning at G3

A pack can declare the claims its final pictures must convey independently of whether
the narration and subtitles are correct. Give each critical visual claim a bounded
interval (`start_ms` inclusive, `end_ms` exclusive on the final timeline), an `id`
unique in the video, the `intended` meaning and a `reference` the reviewer can use.
Give `scene` only when the pack knows the scene ID; do not infer it from a subtitle
cue or the nearest frame. Multiple claims can overlap or belong to the same scene.
Declare a check for each critical moment; a sample from one moment does not stand
for the rest of the scene. A reference can describe an authoritative source, excerpt
or diagram supplied in an existing reviewer `uses` file or in the rubric itself.
The harness does not resolve references or determine whether a claim is true.

For example, a pack can put the following in `claims.json` and list it in its
extraction stage's `uses`. For per-video claims, make the same JSON array an
upstream text artifact and pass the path from the extractor's existing `needs`.

```json
[
  {
    "id": "opening-comparison",
    "start_ms": 1800,
    "end_ms": 2700,
    "scene": "side-by-side",
    "intended": "The indicator is on the left of the divider.",
    "reference": "review-layout.md, opening diagram"
  }
]
```

The command calls `extract_evidence(final, narration, subtitles, destination,
visual_checks=claims)`, where `claims` is that file's path. The helper adds
`visual_checks` to `index.json`; no new pipeline field or reviewer input is needed.
The reviewer still reads the pack's Markdown rubric through `uses`. A rubric could
say: “The divider must be visible at the same time as the indicator. An indicator
clearly to the right contradicts the explanation. An indicator overlapping the
divider might be misleading. If the divider is off-screen or obscured, ask for
evidence that shows both rather than judging from the captions.”

The review file adds a `visual_meaning` array; approximate times or reproduced
captions are not frame anchors. For example:

```json
{
  "defects": [],
  "visual_meaning": [
    {
      "id": "opening-comparison",
      "result": "misleading",
      "frames_ms": [2000],
      "seen": "The indicator straddles the divider and may be read as right of it.",
      "correction": "Place the indicator fully to the left with a visible gap."
    }
  ]
}
```

- `supported`: the cited frames positively depict the declared meaning; the
  reviewer describes what is visible in `seen`. Clean samples alone do not prove
  that an action or critical detail not shown is correct.
- `contradiction`: the cited frame depicts a claim incompatible with the explanation.
- `misleading`: the cited frame plausibly suggests a materially wrong interpretation
  without plainly contradicting the explanation.
- `insufficient_evidence`: the frame is absent, illegible or fails to establish a
  critical detail. `seen` describes what was missing and `correction` asks for the
  needed evidence rather than guessing a drawing change. If the interval contains no
  frame, the harness records this outcome even when the reviewer omits the check.

An observable check needs exactly one assessment. Except for `insufficient_evidence`,
each assessment must cite at least one indexed frame inside the declared interval.
All non-supported results have a `correction`. `reel gate show` reports the span,
cited timestamps, scene or unknown, visible and intended meanings, reference and
correction alongside the G3 revision and the SHA-256 of the exact reviewed final.

These findings go to the owner using the existing `cannot_judge` escalation and
explicit acceptance or rejection; they never route automatic repairs. Other anchored
defects keep their existing repair contract. The pack declaration and frame evidence
are bound to the review file and the normal G3 revision checks; using a changed final
or evidence requires a new review. This is sampled, in-scene evidence, not approval
or evidence of continuous playback. Evidence without `visual_checks` keeps its
previous contract.

## Considered Options

- The reviewer as an ordinary pipeline stage: it cannot run before the gate it protects
  and cannot send defects back without a cycle (above).
- A reviewer before the gate, with the gate moved to a final stage that makes nothing: the
  gate shows only its own stage's outputs, so the owner would see the review file and not
  the script, and the loop still needs harness logic.
- The whole loop inside one agent stage, promoting only a clean result: an interruption in
  round four throws away every run so far, `failures` would count whole loops, and a
  capped loop has nothing to show the owner.
- Counting rounds in `failures` and `max_retries`: a crashed run and a verdict with defects
  are different events, and `max_retries` is set per channel.
- Every open defect blocks: reviewers raise many small points, and the limit is reached
  over style.
- The reviewer sets severity: it could lower a blocker to pass its own review.
- Accepting defects one by one with a separate command: more state, and a waiver tied to
  the artifact hash is lost when the maker runs again.
- A new `needs_decision` video status: older versions, which load state with
  `extra="forbid"`, would reject the file.
- Trusting the AI verdict alone, as the original design allowed for its `ai_chấm` items,
  which it then called a weakness: here only code counts defects and the owner decides.

## Consequences

Pack authors declare the review, its rubric with a severity per code, and the `target` a
defect may name; `reel check` verifies each. Adding a reviewer to a pack changes its stage
ids, and a video already in progress must match the pipeline exactly. A review costs
agent runs: at worst twelve per gate cycle. The stage that makes a video from scenes must
be a separate stage from the stage that renders it, or a G3 defect cannot reach the scene
that caused it.

Today the harness gives an agent stage the official path of every artifact it needs and
runs Codex with `danger-full-access`, and checks a changed official artifact only for gates
already approved. The review stage must therefore work on copies and verify hashes as
described above; fixing the same gap for every agent stage is tracked in #51.

## Owner review by continuous playback at G3

A contact sheet samples instants and ASR checks words; neither records what a
listener heard or whether a comparison holds as the final plays. A pack can opt
in by listing `reel-g3-playback.txt` in the `uses` of the stage that makes the
G3 final. The first line must be `reel:g3-playback:v1` (LF or CRLF), followed by
a JSON object. Both the `uses` entry and the header are required; packs and
videos without this opt-in keep their gate behavior. Reel validates an opted-in
declaration when it loads the pipeline, before any stage runs. Only a G3 stage
without `foreach` can opt in. No agent review declaration is required.

```text
reel:g3-playback:v1
{
  "final": "final-video",
  "criteria": [
    {
      "id": "room-comparison",
      "intervals": [
        {"start_ms": 94000, "end_ms": 98000},
        {"start_ms": 106000, "end_ms": 110000}
      ],
      "keep": "Keep the camera, speaker and listener positions fixed.",
      "change": "Show that only the absorbing material was added."
    }
  ]
}
```

`final` names an MP4 media artifact produced at the gate. Give each criterion a
unique ID, one interval (or a pair to compare), what must stay constant and
what must change over time. Times are millisecond offsets on the final timeline,
with the start included and the end excluded. A criterion about one sound or
motion does not need an A/B example.

Run `reel gate show VIDEO g3` for the promoted MP4 path, SHA-256, G3 revision,
playback revision and each criterion. Open the file in a player; play at normal
speed with sound, then check the specified spans. Record the result separately
from the gate decision:

```sh
reel gate playback VIDEO PLAYBACK_REVISION room-comparison finding \
  --reason "The camera angle changed between the two spans."
```

Use `pass` or `finding` only after actual playback with sound, and describe
what you observed. If you could not check the criterion that way, use
`unavailable` and say why. The harness records the owner's report, not a
claim inferred from ASR, technical checks or agent findings. Stages cannot
record an owner's result. On opted-in G3s every criterion needs an explicit
result before approval, but no result by itself approves, rejects or triggers
repair. The owner can reject without recording playback.

Owner playback receipts are separate from the agent's review file and
`state.json`. Each receipt is keyed by a playback revision that binds the G3
revision, MP4 bytes and pack declaration. A changed playback revision needs
its own receipt. If the declaration changes but G3 remains approved for
the identical MP4, the owner can record the missing playback results without
changing that approval. Completed receipts for an approved G3 cannot be
rewritten, and receipts for other revisions are kept. Earlier gates must be
resolved before recording at G3.

Accepting agent defects can change the final approval revision without
changing what was played; in that case the receipt still shows the G3
revision that the owner played before approval.
