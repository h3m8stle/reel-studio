# reel-studio

`reel` is a command-line shell that orchestrates AI video production.
A channel declares *what* to make (artifacts, stages, checks, gates); `reel`
runs the stages, checks artifacts and stops at human gates. The core never
knows what a video is about.

[Reel 1.0.0 release notes and acceptance evidence](docs/release-1.0.0.md)

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- `git`; `ffmpeg`/`ffprobe` for media checks

## Getting started from the wheel

On macOS, start in an empty directory outside the checkout. Put only the
Reel wheel there (from source, run `uv build --wheel` in the repository
and copy the wheel from `dist/`). No agent sign-in,
recording or speech model is needed for this check.

```sh
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install ./reel-*.whl
reel --version
reel init --pack science-shorts trial
cd trial
reel check
```

Expect the version in the wheel filename and a valid channel. The channel's
`packs/science-shorts/pack.yaml` declares both `short` and `long`.
`reel check` validates declarations; it does not run stages or approve G1.
Only run packs you trust: their commands run on your machine without a sandbox.

Before approving G1, check that the pack fits your channel. Both bundled
science pipelines use Vietnamese speech recognition for production. Choose
a different pack if you need another narration language. Fill in
`g1/positioning.yaml` with your actual positioning, including language and
formats. Run `reel g1 show`, review the draft and use
`reel g1 approve REVISION_FROM_SHOW --by "Your name"` with the displayed
revision. Keep the environment active, [sign in to Codex](#run-an-agent-stage)
and write a brief with the topic and what the viewer should learn. Follow
[Short](#run-a-science-short-to-g2) or [Long](#run-a-separate-science-long)
with a separate brief for each. The Vietnamese media stages need a recording,
FFmpeg and the [local speech runtime](#prepare-the-local-speech-runtime).

## Run the demo pipeline

Run these commands from this repository, where `demo-channel` can be created.

```bash
reel init --pack demo demo-channel
cp examples/demo-positioning.yaml demo-channel/g1/positioning.yaml
cd demo-channel
reel g1 show
# Paste the revision printed by g1 show in place of REVISION_FROM_SHOW.
reel g1 approve REVISION_FROM_SHOW --by "Demo Owner"
printf 'Make a scene about rain.\n' > idea.md
reel check
reel new rain --pipeline demo.text --brief idea.md
reel tick rain
reel status rain
```

The `write` stage copies the brief to `videos/rain/artifacts/write/script.md`.
The channel keeps its harness settings in `channel.yaml`, its active G1 revision
in `g1/active`, and its editable copy of the demo pack in `packs/demo/`.

For a real channel, `reel init <directory>` creates a channel and a blank
`g1/positioning.yaml` draft before any packs are installed. Fill in the draft,
review it with `reel g1 show`, and approve its revision as in the demo. Once
positioning is approved, copy a bundled pack into the channel with
`reel pack add <pack>`, which writes `packs/<pack>/` and records its install
digest in `packs/.installed/<pack>`. Run `reel pack update <pack>` to bring in a
newer kit version and inspect the unified diff. If the kit is still at the
installed version, the command keeps local edits and exits successfully. When
the kit has a newer version and the channel copy has local edits, the command
warns and stops unless `--force` is passed. An existing channel can start by
creating the `g1/` directory and copying the
[blank draft](src/reel/templates/positioning.yaml) to `g1/positioning.yaml`.
Keep detailed research notes in `g1/research.md`. Editing the draft leaves the
current approval active. `reel g1 show` reports both revisions. `reel new` records
the active approved revision in the new video's `state.json`. For v1, the approved
positioning revision is the source of channel identity. `channel.md` remains an
optional notes file and Reel does not read it for production.

`reel status VIDEO` shows the pinned G1 revision. Retries and rejections keep
that revision even if the channel has applied another. To switch one video to
a revision already approved for the same channel, run
`reel g1 switch VIDEO REVISION --return-to GATE`. You may omit `--return-to`
only before any video gate has been approved; Reel then selects the first
gate. The selected gate and those after it need fresh approval. Earlier
approvals and valid artifacts are unchanged; `reel tick` uses the new
positioning for any work it needs to run. The video state retains the previous
G1 pin and the approvals that were reopened.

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
G3 was already approved. Pending and held videos cannot receive another approval
or handoff. Running stages can finish. Clearing a video keeps its pin and valid
artifacts. A hold requires a recorded G1 pin and a gate that can be reopened.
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

Run `reel handoff VIDEO` after approving G3. The pipeline must declare `gate: g3`
on its final production stage with one media file. Reel verifies the current
G3 approval and the file's SHA-256 without rerunning checks. It records the
handoff in the video's `state.json`; repeating handoff for the same final does
not replace that receipt. Handoff does not upload or publish the file.

Each pack declares named pipelines in `pack.yaml`. The CLI qualifies a pipeline
name with its pack, as in `demo.text`. A `command` stage declares its argument list,
any pack files it `uses`, the named artifacts it `needs` and the artifacts it
`produces`. The harness runs the command in the pack directory. It provides the
brief path in `REEL_BRIEF`, a JSON object mapping declared inputs to absolute paths
in `REEL_INPUTS` and a staging directory in `REEL_STAGING`. Declare `brief` under
`needs` when a command reads the brief. The stage writes its declared output
paths relative to staging. After a successful command with every
declared artifact present, the harness runs the applicable checks before promoting
the artifact set as one directory.

A failed stage stops the current tick. Run `reel tick` again to retry it up to
`max_retries` times, which defaults to two retries after the first attempt.
A change to the failed attempt's fingerprint starts a fresh set of attempts,
even if the stage has never completed. After an interruption, tick restarts the
interrupted stage and keeps completed stages. If the interrupted tick's command
is still running, wait for it to exit before retrying. Each video records its
progress in `state.json`.

A stage can list video parameter names under `params` in `pack.yaml`. Set their
values under `params` in the video's `video.yaml`. Values can be strings,
booleans, numbers, or null. The command receives only the keys it declared as
a JSON object in `REEL_PARAMS`. A declared key with no value stops the tick before
that stage starts.

A pack can declare heavy runtime dependencies under `dependencies` in `pack.yaml`
with a `version`, a setup `command`, and any pack files the setup `uses`. Stages
and pack command checks list the dependencies they require under `dependencies`.
When a dependent stage or check runs, the harness prepares each version once in
the shared cache (`REEL_CACHE_DIR`, `XDG_CACHE_HOME/reel`, or `~/.cache/reel`,
passing `REEL_DEPENDENCY_NAME`, `REEL_DEPENDENCY_VERSION`, and
`REEL_DEPENDENCY_DIR` to the setup command) instead of copying heavy directories
into the channel repository. Setup runs in a verified copy of only the files in
`uses`, with their pack-relative paths and executable bits preserved. List the
setup script and all its local inputs. Use snapshot-relative paths for pack
executables (for example, `./tools/setup`) and pack file arguments. Reel rejects
executables pointing back into the live pack, including through `PATH`; it does
not rewrite arguments. The supervisor checks the selected path again just before
launch, but checking and executing are not atomic. Do not change executable
links during setup. Write persistent outputs only to
`REEL_DEPENDENCY_DIR`. Changing a setup file's executable bits also invalidates
the cache entry. Setup may write scratch files in its working directory, but
must leave declared `channel.yaml` inputs unchanged. Keep all writers in the
setup process group and wait for them to finish before returning. Workers that
deliberately detach are not supervised. If Reel cannot confirm that writers
stopped, it leaves the entry unavailable. Before removing a quarantined entry
and its `.attempt` record, confirm that no setup process can still write to it.

Command stages and pack checks receive the prepared
paths in `REEL_DEPENDENCIES`, and agent stages receive them under `dependencies`
in their stage context. Changing a declared dependency's version, command, or
`uses` files marks only the stages that depend on it stale.

`reel status` reports `stale` when a completed stage's own fingerprint has changed.
It reports `waiting` for completed stages whose upstream outputs are pending.
Before each run, `reel tick` captures the stage declaration, the contents of its
`uses` files, its declared input artifact hashes, and the values of the parameters
it reads in a fingerprint.
A previously completed stage without a fingerprint runs once to record it.
After a rerun, stages that consume unchanged artifact contents can reuse their
existing outputs.

### Run an agent stage

Install the CLI for the stage's `agent` and sign in with its subscription account:

- `codex`: `codex login` with ChatGPT.
- `claude`: `claude auth login --claudeai` with a Claude subscription, not Claude Console.
- `agy`: `agy login` with a Google account, not a Google Cloud project. Use Antigravity
  CLI 1.5.28 or newer and find available model slugs with `agy models`. Remove any
  `modelProvider: gemini` override; it selects Gemini API-key mode. If your Antigravity
  policy blocks reads outside its workspace, allow reads only for the declared stage
  inputs and pack files the stage needs. Reel does not override your permission rules.

Declare the adapter, a model available to that account, and a UTF-8 prompt file
relative to the pack directory. Claude Code and Antigravity run text stages;
video review still uses Codex. Reel does not use paid API keys for these adapters.

```yaml
pipelines:
  text:
    stages:
      - id: write
        executor: agent
        agent: codex
        model: gpt-6.2-sol
        prompt: prompts/write.md
        needs: [brief]
        produces:
          script:
            path: script.md
```

The agent receives the video's pinned G1 positioning, the paths of declared
inputs and files in `uses`, and the declared video parameters. It writes the
declared outputs relative to staging, using the tools its CLI permits without
an interactive prompt. The fingerprint includes the adapter, model, prompt, and
any additional pack files in `uses`. `reel check` validates the pack without
running an agent and rejects ordinary agent stages with `media: true` inputs
or outputs. An agent run that takes longer than 45 minutes is stopped, with
every process it started, and counts as a failed attempt.

An agent that cannot proceed can write its reason in `BLOCKED.md` at the staging
root. A blocker or failed check prevents promotion. After a gate rejection, the
agent receives the owner's note and a copy of the rejected artifacts to revise
in staging. Keep the rejected artifacts and their output declarations intact
until a replacement passes checks.

## Check staged artifacts

Add a `checks` mapping to `pack.yaml` or `channel.yaml`. Each check targets an
artifact by its name under `produces`. A pack check applies within that pack and a
channel check applies to matching artifacts in every installed pack. Both run
when they target the same artifact.

```yaml
checks:
  script-not-empty:
    artifact: script
    command: [sh, checks/script-not-empty.sh]
    uses: [checks/script-not-empty.sh]
```

The checker runs from the directory of the declaring file. It receives the absolute
staged path in `REEL_ARTIFACT`. For the example above, the script could contain
`test -s "$REEL_ARTIFACT"`. Checks must read the artifact without changing it and
declare all files they depend on under `uses`. Exit `0` to pass, `1` to reject the
artifact and `2` or higher to report an execution error. A check also reports an
execution error if it cannot start or exceeds its 120-second time limit.

Checks block by default. Use `blocking: false` to report findings as warnings.
A blocking failure leaves the previous official artifacts intact. Checks read an
independent snapshot of the stage output. Each video reuses a check's latest pass
or rejection when the check definition and the snapshot's contents, declared path,
and permission bits still match. Execution errors are tried again on eligible ticks.
Run `reel check` to validate declarations without executing commands.

## Run a science Short to G2

In a channel with an approved G1 that supports sourced science explainers,
save your brief as `brief.md`. Use the [example Short brief](examples/science-short-brief.md)
to describe one viewer segment within the channel's audience, what they already
know, a relevant opening, and what they should be able to explain afterward.
The audience section is optional: a topic-only brief still works and the pack
uses the video's pinned G1 audience. Run `reel pack add science-shorts` only if
you did not already install the pack at initialization.

```sh
reel check
reel new cold-glass --pipeline science-shorts.short --brief brief.md
reel tick cold-glass
reel gate show cold-glass g2
```

The pack researches the brief first and writes a Short script in the language
set by G1. The script has claim markers in its narration and a source entry for
each marker. A blocking check validates those links. The reviewer checks whether
each source actually supports its claim and whether the opening, assumed
knowledge, vocabulary, and takeaway fit G1 and the brief. Material audience
mismatches are reported as `positioning-mismatch` with a narration excerpt
and a suggested fix. At G2, read the narration aloud, check it against the
brief, and follow the source links before approving or rejecting it.

This review checks the script, not the rendered Short or actual viewer
comprehension. For an audience check, ask an intended viewer to watch the
finished Short once and explain the takeaway in their own words. See the
[research notes](docs/research/short-audience-fit.md) for the rationale.

If you already installed `science-shorts`, review the pack update before
applying it. Updated prompts and rubrics can make existing G2 work stale;
this update is not the append-only legacy migration below.

### Preview Vietnamese narration and style after G2

**Legacy migration only:** Skip this paragraph for videos created with the
bundled 1.0.0 pack. For a schema-v1 Short approved on an older G2-only pack,
back up the channel and keep its original pack.
Append the new stages, checks and files without replacing the original stage
definitions, prompts or tools. Run `reel check` and `reel upgrade cold-glass`
before adding the parameters below. To roll back before doing any new work,
restore the original pack first, then run `reel upgrade cold-glass --rollback`.
After work starts, restore the pre-upgrade snapshot instead.

#### Prepare the local speech runtime

Activate the Python 3.12 virtual environment with Reel installed: the pack's
`python3` on `PATH` must be able to import `reel.video_evidence`. On macOS,
install FFmpeg with libx264 and ffprobe. Prepare Codex and an isolated local speech
runtime once per machine. Preview alignment uses multilingual `small`, not
`small.en`. Final assembly and evidence extraction use `large-v3-turbo`
(about 1.6 GB extra) in the same runtime. The decoder pin avoids an
incompatible change in PyAV 19. `tick` never installs or downloads models.

```sh
export REEL_WHISPER_HOME="$HOME/.cache/reel/whisper-small-1.2.1"
export REEL_RECORDINGS="$HOME/Recordings/reel"
rev=536b0662742c02347bc0e980a01041f333bce120
mkdir -p "$REEL_WHISPER_HOME/$rev" "$REEL_RECORDINGS"
uv venv --python 3.12 "$REEL_WHISPER_HOME/runtime"
uv pip install --python "$REEL_WHISPER_HOME/runtime/bin/python" faster-whisper==1.2.1 av==16.1.0
for file in config.json tokenizer.json vocabulary.txt model.bin; do
  curl -fLSs "https://huggingface.co/Systran/faster-whisper-small/resolve/$rev/$file" \
    -o "$REEL_WHISPER_HOME/$rev/$file" || break
done
```

Existing channels keep their own pack copy. Back up the channel and rehearse
the update on a copy first. Review the `reel pack update science-shorts` diff:
for a Short already in progress, carry over only the Turbo `recognize.py`,
the spelling comparison changes in `final_speech.py` and the removal of
`transcribe.py` from `final` and `extract` `uses`. On Short-only packs retain
the existing decoder call and entry point; replacing the entire file would
require the newer format tools. Keep earlier stages and their tools intact.
Run `reel check` before continuing. An older `recognize.py` cannot check Turbo.

If you already prepared `small`, keep it and its runtime. Add Turbo in a
separate revision directory. From the installed `science-shorts` pack directory,
check the runtime versions and SHA-256 of all five files before running a video.
Extra files, links and incomplete downloads block verification.

```sh
rev=0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf
mkdir -p "$REEL_WHISPER_HOME/$rev"
for file in config.json preprocessor_config.json tokenizer.json vocabulary.json model.bin; do
  curl -fLSs "https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo/resolve/$rev/$file" \
    -o "$REEL_WHISPER_HOME/$rev/$file" || break
done
"$REEL_WHISPER_HOME/runtime/bin/python" -I -B -- recognize.py --check
```

Keep both environment variables exported when running Reel. Read only the
approved narration, omitting claim IDs and source notes. Convert the take to
PCM WAV (at most 90 seconds) before hashing it. Keep this file outside Git
and back it up: restoring a clone requires the same bytes.

```sh
ffmpeg -i take.m4a -vn -ac 1 -ar 48000 -c:a pcm_s16le take.wav
digest=$(shasum -a 256 take.wav | cut -d ' ' -f 1)
cp take.wav "$REEL_RECORDINGS/$digest.wav"
echo "$digest"
```

In `videos/cold-glass/video.yaml`, keep the pipeline and set these parameters
under a single `params` key. Use the printed lowercase digest. Never overwrite a
take in place: copy a new recording under its own digest and update the parameter.

```yaml
params:
  recording_sha256: "<digest>"
  art_direction: ""
```

Run `reel tick cold-glass`, then `reel gate show cold-glass style`. Fix missing
files or a wrong runtime before retrying: command failures use the retry budget.
The gate lists the three stills. On macOS, open the matching take and full
subtitles alongside them from the channel root:

```sh
open videos/cold-glass/artifacts/voice/voice.wav
open -t videos/cold-glass/artifacts/plan/captions.srt
```

Under `videos/cold-glass/artifacts/`:

- Listen to `voice/voice.wav` against the approved narration. Compare
  `plan/captions.srt` with `plan/alignment.json`: `heard_ms` lists recognized
  words and times, and `estimated_words` flags one-based positions in the
  narration without exact timing anchors. Captions use G2 wording, not ASR
  guesses. They are not evidence that the take matches G2.
  For quantities, use an exact literal transcription or read a single digit
  or a decimal with one digit on each side of the point in mL, for example
  `0.5 mL` as `không phẩy năm mi li lít`. Check the recording and transcript
  if the planner cannot match a complete quantity in context. It does not
  convert units or guess missing values.
- Check the ordered beats in `plan/scenes.json`. Codex draws three samples
  from the script and `plan/beats.json` without receiving the recording.
  Open `style/hook.svg`, `style/mechanism.svg` and `style/payoff.svg` in a
  browser. Check the explanation, contrast and Vietnamese captions at phone size.
  The style revision covers the take and full timing plan as well as these frames.
- Reject the `style` revision with a note to record feedback. Before ticking
  again, put illustration corrections in `art_direction`, or replace the take
  and its digest for voice corrections. Rejection alone reruns the gated
  compositor, not the upstream illustrator or recording import.

### Render the Short and inspect G3

After the owner approves `style`, run `reel tick cold-glass`. If a sample
was edited by hand, regenerate it from the declared artwork and review the
new style revision. Codex draws each scene against the verified samples.
AppKit and FFmpeg render silent 1080×1920 clips at 30 fps with burned-in
Vietnamese captions. After an interruption, tick again. For an exhausted item,
fix the cause and use `reel tick cold-glass --retry-item 'render[scene-002]'`.

The final MP4 must be 9:16, at most 90 seconds, with one voice track at
−12 ±1 LUFS, true peak at most −1 dBTP and no abnormal silence. Reel compares
speech decoded from the MP4 with G2 before promotion and again when extracting
review evidence. Missing, uncertain or different words block the run even when
the subtitles are correct. Check the reported word against the recording;
the local recognizer can reject a correct take.

Each check transcribes the decoded audio once, without script or caption hints.
Evidence keeps the words as heard. Comparison allows only the same-tone open
/i/ spellings in a small set of lowercase two-syllable expressions in prose
(e.g. `kĩ thuật` and `kỹ thuật`), not a general `i`/`y` substitution. The
second syllable must match. Names, quoted text and measurements are not
spelling variants. See [VNU's examples](https://ussh.vnu.edu.vn/vi/news/nhan-vat-su-kien/van-de-phan-biet-viet-i-ngan-va-y-dai-9119.html)
and the [dictionary discussion of descriptive usage](https://vhds.baothanhhoa.vn/li-ti-la-tu-han-viet-hay-thuan-viet-28413.htm).

An independent reviewer checks the contact sheets, timed speech and captions
before G3. A blocking drawing defect goes back to the matching scene. Run
`reel gate show cold-glass g3` to inspect the review and any unresolved defects.
Watch and listen to `videos/cold-glass/artifacts/final/final.mp4` in full:
the sheets are samples, not a substitute for owner review.

## Run a separate science Long

Use a fresh channel with approved Vietnamese positioning that includes `long`.
For a new channel, start with `reel init --pack science-shorts trial`, enter
`trial` and complete G1. If the channel already has a pack copy, adding a
pipeline to the kit does not change that copy. Back up before updating:
shared media tools changed, so updating can make post-G2 Short stages stale.
Keep the accepted Short channel on its existing copy during a Long trial.

```sh
reel check
reel new dew --pipeline science-shorts.long --brief long-brief.md
reel tick dew
reel gate show dew g2
```

Use a separate brief, not a second output from a Short. Follow the Short
instructions above for G2, the pinned local speech runtime, `recording_sha256`
and `art_direction`. For Long, aim for three minutes and supply a PCM WAV of
**150–209 seconds**. The upper bound leaves room for encoding. Review the three
landscape boards at `style`: art on the left, Vietnamese captions on the right.
After approval, run `reel tick dew`. To retry an exhausted scene after fixing
the cause, use `reel tick dew --retry-item 'render[scene-002]'`.

Run `reel gate show dew g3` and watch `videos/dew/artifacts/final/final.mp4`.
The Long is 1920×1080 at 30 fps. Its blocking checks require MP4, 16:9,
150–210 seconds inclusive, audio and the same audio quality as Short. The
same decoded speech comparison and independent review apply; inspect all
numbered contact sheets, not just the first. Channel checks target artifact
keys: use `artifact: long-final` for Long, not `artifact: final` (Short).
Declare a check for each key if both formats need it.

## Media artifacts

Set `media: true` on every artifact produced by a media stage. Keep scripts and
other text artifacts in separate stages. For a new video, `reel new` adds each
media path and staging to the video's Git ignore rules. After cloning a channel,
run `reel status VIDEO` to see missing media and `reel tick VIDEO` to regenerate it.

Use `builtin` in place of `command` to check a media file with `ffprobe`.

```yaml
checks:
  final-format:
    artifact: final
    builtin: {kind: format, format: mp4}
  final-frame:
    artifact: final
    builtin: {kind: aspect_ratio, width: 9, height: 16}
  final-duration:
    artifact: final
    builtin: {kind: duration, max_seconds: 90}
  final-audio:
    artifact: final
    builtin: {kind: audio_present}
```

The format check supports `mp4` and `wav` and inspects the file contents. An
MP4 candidate needs compatible audio and video sample entries. It is rejected
if its container uses QuickTime track handlers, even when it declares an MP4
brand. The aspect ratio is measured on the bounding frame of the main video
stream after applying pixel aspect ratio and rotation. Duration bounds are
inclusive and can use either
`min_seconds`, `max_seconds`, or both. The audio check accepts any audio stream,
including a silent track.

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
(ADR-0017). Name a review stage with `review:` on the gated stage, and declare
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
severities it was judged with. A review file edited after promotion no longer
matches the gate's revision: the review stage runs again.

Code computes the verdict. Blocker and major defects block; minor defects are
only listed. While blocking defects are open, the reviewed stage runs again
with them: an `agent` stage in its prompt, a `command` stage in the JSON file
named by `REEL_REVIEW_DEFECTS`. From the second review, the reviewer receives
its previous defects, must mark each one `open` or `resolved`, and may add new
defects only as blockers. Once no blocking defect is open, the gate waits for
you as usual.

The gate also waits, with a reason, when a limit stops the loop: five reviews
(`round_cap`), twelve agent runs for the gate cycle including retries
(`run_cap`), the same defects after a rerun (`no_progress`), a required item the
reviewer cannot judge (`cannot_judge`), or a reviewer that failed past its
retries (`reviewer_failed`). The run cap also stops the reviewed stage: if it
never produced anything, the gate waits with nothing to approve, and you reject
it with a note to start a new cycle. `reel status` and `reel gate show` show the
verdict, the counts, the open blocking defects and the reason; `gate show` also
lists minor defects. Such a gate is approved only with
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

Video state keeps schema version 1 with optional gate and fingerprint records.
This release can read videos created before gates. An older release that
predates fingerprints cannot read state written by this release.

## Development

```bash
uv sync
uv run pre-commit install
uv run pytest
uv run reel --version
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch, commit and pull request rules.

### Caption presentation in a pack

Packs can opt in to stable phrase captions or timed, non-color-only emphasis
without changing their renderer or adding a gate. See the
[caption presentation guide and runnable examples](examples/caption-presentation/)
for separate timestamped exports and binding the preview to the final.

### Running one stage for each item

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

The source must be a list of at most 1000 items in at most 1 MiB, and YAML
anchors and aliases are rejected. Use a stable ID across edits and reordering. Changing an item reruns that
item. Reordering changes the order supplied to downstream stages. Failed
attempts count against the item's retry limit. After fixing an external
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

A gate attached to a `foreach` stage reviews the whole collection, in order,
under one revision, so a new order is reviewed again. Rejecting it reruns the
reviewed members one by one; an interrupted tick resumes with the ones left.
An agent item revises its own previous output with the note. A command can read
the note from the path in `REEL_REJECTION_NOTE_FILE` during a rejected item
attempt; make the output depend only on the item and inputs, because a lost
media item is made again without the note and keeps the approval only if its
bytes match. New videos using a `foreach` pipeline use state version 2.

To extend a completed v1 video in place, first take a pre-upgrade channel
snapshot, including ignored files, and rehearse on a copy. Append the new
stages (including `foreach`) to the existing pipeline without replacing its
original stages or their inputs. Run `reel check`, then `reel upgrade VIDEO`.
The upgrade verifies the pinned G1 snapshot, the completed stages in their
original order, artifact hashes, and recorded gate approvals. It adds pending
stages and any new media ignore rules without running a stage or changing a gate. Other v1 videos using the
edited pipeline still need their own upgrade or the original pipeline.

Before starting new work with `reel tick VIDEO`, you can restore the original
pack and run `reel upgrade VIDEO --rollback` to restore the exact v1 state and
ignore file. This uses a local backup in the video's `.staging/` directory;
Git must ignore that directory and the backup files before an upgrade can start.
Rollback refuses to overwrite changes to `state.json` or `.gitignore`, including
manual edits made before the first tick. If the upgrade is interrupted, keep
that backup and retry the upgrade or restore the original pack and roll back.
Once work has started or either file has been edited, use the pre-upgrade channel
snapshot instead so state and artifacts stay together.

Cross-review does not cover items or collections yet: `reel check` rejects a
stage with `review:` or a review stage that declares `foreach` or
`needs_collections`.
