# reel-studio

`reel` is a command-line shell that orchestrates AI video production.
A channel declares *what* to make (artifacts, stages, checks, gates); `reel`
runs the stages, checks every artifact, keeps spend in budget and
stops at human gates. The core never knows what a video is about.

> Status: early development. See the open issues and pull requests for progress.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- `git`; `ffmpeg`/`ffprobe` for media checks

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

`reel status` reports `stale` when a completed stage's own fingerprint has changed.
It reports `waiting` for completed stages whose upstream outputs are pending.
Before each run, `reel tick` captures the stage declaration, the contents of its
`uses` files, its declared input artifact hashes, and the values of the parameters
it reads in a fingerprint.
A previously completed stage without a fingerprint runs once to record it.
After a rerun, stages that consume unchanged artifact contents can reuse their
existing outputs.

### Run a Codex agent stage

Install the Codex CLI and sign in with a ChatGPT account using `codex login`.
Declare an adapter, a model available to that account, and a UTF-8 prompt file
relative to the pack directory.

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
inputs and files in `uses`, and the declared video parameters. Codex runs pack
tools with the channel owner's permissions and writes the declared output paths
relative to staging. The fingerprint includes the adapter, model, prompt, and
any additional pack files listed in `uses`. The `reel check` command validates
the pack without running Codex and rejects agent inputs or outputs marked
`media: true`.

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

Inspect the artifacts and pass the revision shown by `gate show` to
`reel approve VIDEO GATE REVISION`. If you edit an artifact, run `gate show` again
for the new revision. Approval runs only applicable blocking checks with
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
