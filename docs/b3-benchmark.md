# Benchmark a vertical B3 explainer

Use this protocol and the [fillable scorecard](b3-benchmark-scorecard.md) for one
vertical explainer segment. The channel owner and a second, independent reviewer
answer two separate questions: does this build meet the minimum on its own, and
is it at least as good as a comparable reference? This review does not approve a
preview or pass G3. Passing G3 or improving on a static control is not evidence
of parity with the reference. One pair says nothing about the rest of a batch.

## 1. Lock the reference before rendering

1. Describe what the target viewer should understand, the actions and spoken
   cues that explain it, the intended duration range, and the 9:16 presentation.
   Describe difficulty in observable terms: number of steps or moving objects,
   causal relationships, and how precisely action must line up with narration.
   Write down the success criteria and the spans or story beats to assess.
2. List candidates the reviewers are authorized to watch, such as an approved
   local export or an official, lawful viewing link. Record the source, version
   or stable identifier, start and end timecodes, and why each candidate is
   eligible or not. Use the source as a viewing reference only; do not download,
   re-upload, insert, or recreate sample footage. Keep private references and
   completed scorecards in access-controlled storage, not in the repository.
3. Require the same explanatory task, comparable difficulty and duration, and
   the same aspect ratio. The reference must show the relevant beats in motion
   with audible narration, under the proposed viewing conditions. Prefer the
   closest match on those criteria; record the reason for choosing it over
   other eligible candidates. A static board, a cropped landscape clip, or a
   similar-looking clip that never explains the action is not a substitute.
4. Before rendering, both the channel owner and independent reviewer must
   confirm the target, rubric, and chosen excerpt (or **No eligible comparator**
   if nothing qualifies). Record each person's name or identifying signature
   and the date, time, and time zone of their confirmation on the scorecard.
   Without a comparator, the build may still be checked on its own.
   Do not swap in a reference after seeing the output; if a locked
   reference becomes unavailable, record missing evidence for that round.

## 2. Watch the pair on a phone

- Record the B3 build ID or revision, the SHA-256 of the exact MP4 being viewed,
  and its excerpt timecodes. Keep the source and timecodes for the comparator in
  the same record. A new render or edit with a different hash needs a fresh
  review; don't carry forward scores from the old build.
- Have a session organizer assign neutral labels A and B, keep the identity key
  separate from the reviewers' copies, and pick the first reviewer's order at
  random. The second reviewer sees the pair in reverse order. Hide filenames,
  build and source labels, and other identifiers where possible without
  altering the media. Note any unavoidable clues or recognition; don't claim
  the session was blind when it wasn't.
- Each reviewer watches both full excerpts continuously at **1× with sound** on
  a phone in portrait orientation. Keep the player or target-interface mode,
  screen size, and audio setup the same within each pair as far as possible;
  record differences. Rewatch marked spans at 1× for notes. A muted replay can
  help check caption legibility but doesn't replace the sound-on pass. A still,
  transcript, waveform, or technical check can't stand in for watching and
  listening.
- Reviewers submit separate notes before discussing impressions or revealing the
  key. Record actual order, conditions, timecodes and what was seen or heard.
  Do the minimum checks for both labels so the build needn't be identified;
  only the build's checks count. For comparisons, cite a span in each excerpt;
  for defects, note the scene or cue ID if known and what needs to change.
  If playback or evidence is missing, record why instead of guessing.

## 3. Record two outcomes, without averaging

| Minimum acceptance (B3 build only) | What to verify at 1× |
| --- | --- |
| Correct meaning | The image and action convey the intended relationship and do not contradict or misleadingly imply something else. |
| Readable Vietnamese | Accents and wording are correct; phrases break naturally and stay legible long enough, clear of action and interface overlays. |
| Sync with narration | The action and any timed emphasis land with the words they illustrate; the effect doesn't appear before its cause. |
| Visible action | The important action stays in frame and is not hidden by captions, props, or effects. Pans, shakes and caption changes alone do not demonstrate movement by the subject. |

Each reviewer marks each check **Pass**, **Fail**, or **Insufficient evidence**.
The minimum is **Met** only if both pass every check. Any failure means **Not
met**; with no failure but an unverified check or missing review, record
**Not verified**. Repair and re-review the exact new build as needed.

| Head-to-head (B3 build vs. locked comparator) | What to compare |
| --- | --- |
| Pacing | Is there time to follow each beat and its result? Do holds and transitions support the explanation rather than rush it or make it drag? |
| Animation | Can viewers follow the action through preparation, contact or change, and result? Purposeful movement matters more than camera or overlay effects. |
| Consistency | Do the subjects, visual cues, and spatial relationships remain coherent across beats and cuts? |

For each criterion use **Not worse**, **Worse**, or **Insufficient evidence**
when translating the blind A/B notes to build-versus-reference after both
submissions are in. Parity is **Demonstrated** only when both reviewers
independently find the build **Not worse** on every comparable criterion of
the locked rubric. A disagreement on whether the build is worse, any worse
rating, a missing reviewer, an ineligible or unavailable comparator, or an
unassessable criterion means **Not demonstrated**. Don't average away a worse
rating or count missing evidence as equality. If the two reviewers explicitly
exclude a criterion as inapplicable before rendering, limit any result to the
remaining named criteria; don't report unqualified parity. If none remain,
there is no comparison. Report minimum acceptance and parity side by side; a
comparison cannot rescue a failed or unverified minimum.

## Worked example: toy car pushing a block

This is a hypothetical scorecard exercise, not a report of watched media or an
endorsement of a real source. The 9:16 brief is a 10–20 second narrated excerpt
for beginners: a toy car rolls down a ramp on the first cue, then touches and
moves a block on the second cue. Comparable difficulty means two interacting
objects, two spoken cues, and a visible approach → contact → result. A
hypothetical authorized local clip with the same task at `00:22–00:36` would be
eligible if the owner and reviewer confirm it before rendering. A 9:16 montage
of toy cars without a narrated cause and effect would not qualify. In a real
record, supply the source identifier, approval and exact build/hash instead of
using this example as evidence.

| Possible result | What the coordinator records |
| --- | --- |
| Both reviewers pass the four minimum checks. The owner finds pacing not worse; the independent reviewer finds it worse because the build cuts away from the moving block (`00:08–00:09`) sooner than the reference (`00:31–00:33`). Both find animation and consistency not worse. | **Minimum: Met. Parity: Not demonstrated** — disagreement on pacing, not a tie. Keep both notes. |
| The locked reference can't be played with sound. Both reviewers can still watch the build with sound and pass all four minimum checks. | **Minimum: Met. Parity: Not demonstrated** — missing comparator evidence. Don't silently substitute another excerpt or infer parity from stills. |

To rehearse the form, give both reviewers the same authorized pair for a case
like this. Have them fill separate copies after phone playback at 1× and in
opposite orders. Then apply the outcome rules to their notes. Without that
playback, the scenarios above only illustrate how the rules work.

Related: [B3 pilot (#161)](https://github.com/h3m8stle/reel-studio/issues/161),
[quality specification (#165)](https://github.com/h3m8stle/reel-studio/issues/165),
[visual meaning (#116)](https://github.com/h3m8stle/reel-studio/issues/116),
[continuous playback (#117)](https://github.com/h3m8stle/reel-studio/issues/117),
and [caption presentation (#118)](https://github.com/h3m8stle/reel-studio/issues/118).
