# Review and approve artifacts

## Review pipeline artifacts

Add an optional `gate` ID to a stage in `pack.yaml`. Each ID must be unique
within that pipeline. The gate covers all artifacts declared in that stage's
`produces` mapping and pauses `reel tick` after the stage passes its checks and
promotes its artifacts. Use `reel status VIDEO` to see stage progress and all
gate states. `reel gate show VIDEO [GATE]` shows the active gate by default or
the gate you name, with its artifact paths and review revision when available.

`reel gate show` previews gated Markdown and plain-text files up to 32 KiB
alongside the revision and cross-review. Use `--full-content` to display
complete text files after verifying their contents against the gate revision,
or `--no-content` for just the paths and gate metadata.

Inspect the artifacts and pass the revision shown by `gate show` to
`reel approve VIDEO GATE REVISION`. If you edit an artifact, run `gate show` again
for the new revision. If the stage has a reviewer, run `reel tick VIDEO` after
editing to review the changed artifact before you inspect the new revision.
Approval runs only applicable blocking checks with
missing or outdated results. A failed check leaves the gate waiting. A changed
artifact revision needs approval again even if a later stage has already run.
When a rerun produces the same approved revision, the existing approval still
applies. After an approval, run `reel tick VIDEO` to continue.

Use `reel reject VIDEO GATE REVISION --note "Describe what to change"` to record
feedback and return the producing stage for another attempt. The next tick
preserves the official artifacts until the replacement passes its checks and is
promoted. The gate then opens a new review round.

If an approved artifact goes missing after a later stage starts and its producing
stage still has the same fingerprint, restore the approved artifact before
continuing. A stale producing stage can create a replacement through the usual
staging and review process.

### Cross-review before a gate

A second agent can review a gated stage's text artifacts before you see them
([ADR-0017](adr/0017-cross-review-blocks-until-no-open-defects.md)). Name a review stage with `review:` on the gated stage, and declare
that stage as an `agent` stage with a `rubric`:

```yaml
- id: write
  executor: agent
  agent: codex
  model: gpt-6.2-sol
  prompt: prompts/write.md
  gate: script-review
  review: check-script
  needs: [brief]
  produces:
    script:
      path: script.md
- id: check-script
  executor: agent
  agent: codex
  model: gpt-6.2-astra
  prompt: prompts/review.md
  rubric: {criteria: rubric.md, severities: severities.yaml}
  uses: [rubric.md, severities.yaml]
  needs: [script]
  produces:
    review:
      path: review.json
```

`criteria` is the Markdown rubric. `severities.yaml` fixes the severity of every
defect code and may list rubric items the reviewer must judge:

```yaml
severities:
  factual-error: blocker
  weak-hook: major
  typo: minor
required: [sources]
```

`reel check` rejects a review stage that uses the same agent and model as the
stage it reviews, lacks either rubric file or the `severities` table, produces
anything other than one `review.json`, or needs a log or `BLOCKED.md`. It also
rejects any stage that needs a review artifact. A review stage may read only the
reviewed stage's artifacts and those of the stages it depends on. It runs right
after that stage, in its own scratch directory, on copies of its `needs`, the
brief and its pack files, with the channel identity in its prompt. It never
sees the other stage's log or `BLOCKED.md`. If it changes an official artifact,
the run fails and text artifacts are restored. Its fingerprint covers what it
reads, its rubric files, agent and model, so changing them reruns only the
review stage.

The reviewer writes `review.json` without a verdict:

```json
{"defects": [{"code": "factual-error", "location": "line 3", "excerpt": "rain is dry",
              "suggestion": "Rain is water.", "target": "write"}],
 "cannot_judge": [{"item": "sources", "reason": "No access to the cited paper."}]}
```

Each defect names a rubric code, a location, an excerpt that must occur in the
reviewed artifacts once whitespace is normalised, a suggestion, and the reviewed
stage as `target`. An optional `severity` may raise the rubric's severity but
never lower it, and an optional `status` is `open` (the default) or `resolved`.
An invalid file fails the run like a crash: it counts towards `max_retries` and
is never promoted. Before promotion the harness writes each defect's severity, as
computed from the rubric, into the file, so an approved review keeps the
severities it was judged with. Before approval, editing the promoted review file
invalidates it and the review stage runs again.

Reel computes the verdict. Blocker and major defects block; minor defects are
only listed. A `cannot_judge` entry escalates to the owner, even with no open
blocking defects. The rubric has no optional-item declaration, so an unknown
item also escalates. If `reel status` or `reel gate show` asks you to settle the
review, run `reel tick VIDEO` before deciding on the gate.

Otherwise, while blocking defects are open, the reviewed stage runs again
with them: an `agent` stage in its prompt, a `command` stage in the JSON file
named by `REEL_REVIEW_DEFECTS`. From the second review, the reviewer receives
its previous defects, must mark each one `open` or `resolved`, and may add new
defects only as blockers. Once no blocking defect is open, the gate waits for
you as usual.

The gate waits for the owner when a reviewer cannot judge an item (`cannot_judge`)
or when the loop stops: five reviews (`round_cap`), twelve agent runs for the
gate cycle including retries (`run_cap`), the same defects after a rerun
(`no_progress`), or a reviewer that failed past its retries (`reviewer_failed`).
The run cap also stops the reviewed stage: if it
never produced anything, the gate waits with nothing to approve, and you reject
it with a note to start a new cycle. `reel status` and `reel gate show` show the
verdict, the counts, the open blocking defects and the reason, including any
unjudged item and why it could not be judged. `gate show` also lists minor
defects. Such a gate is approved only with
`reel approve VIDEO GATE REVISION --accept-defects --reason "..."`. The reason
and the accepted defects, keyed by code and excerpt, are kept in `state.json`
and in the approved revision. The same defect raised on a later revision no
longer blocks. Rejecting with a note, or approving, resets the loop and gives the
review stage fresh retries; the next reviewer receives your rejection note, which
outranks the rubric.

If a writer runs out of retries while fixing a text review (`repair_failed`),
G2 keeps the last draft and shows the blockers and the last writer error.
You can reject that revision with a note, but cannot approve it even with
`--accept-defects`. Changing the brief or writer prompt, or increasing retries,
can also allow another attempt within the gate's run limit. A command writer
reads the note from `REEL_REJECTION_NOTE_FILE` on the rejected attempt and
during subsequent repairs in that cycle.

While a gate is approved its review is frozen: editing the rubric or the reviewer's model
does not run the review again.

#### Restore an approved G3 review

If an approved G3 revision binds a `review.json`, the file must still be a
regular file with its original contents, even if you approved with
`--accept-defects`. If the file is missing, changed, or replaced by a symlink,
`reel status` and `reel gate show` report G3 as blocked. `reel tick` and
`reel handoff` stop; Reel does not rerun the reviewer to replace the file.

Restore the original bytes as a regular file at the path reported by Reel.
The existing approval then applies again without reapproval. An approval that
did not bind a review file does not depend on a review file from a prior round.

Videos without per-item stages use state schema version 1 with optional gate
and fingerprint records. Reel can read videos created before gates, but older
releases that predate fingerprints cannot read state written by this release.
For state version 2, see [upgrading an existing video](per-item-stages.md#upgrade-an-existing-video).

After final approval, see [handoff](channels.md#hand-off-an-approved-final).
