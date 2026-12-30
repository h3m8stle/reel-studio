# Author a pipeline

Define stages and checks in a channel’s editable pack copy. See
[channel setup](channels.md) to install one, or start with the bundled
[demo pack](../src/reel/packs/demo/pack.yaml). Only run packs you trust: their
commands run on your machine without a sandbox.

## Declare a command stage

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

## Set video parameters

A stage can list video parameter names under `params` in `pack.yaml`. Set their
values under `params` in the video's `video.yaml`. Values can be strings,
booleans, numbers, or null. The command receives only the keys it declared as
a JSON object in `REEL_PARAMS`. A declared key with no value stops the tick before
that stage starts.

## Cache shared runtime dependencies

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

## Retry stages and resolve stale outputs

A failed stage stops the current tick. Run `reel tick` again to retry it up to
`max_retries` times, which defaults to two retries after the first attempt.
A change to the failed attempt's fingerprint starts a fresh set of attempts,
even if the stage has never completed. After an interruption, tick restarts the
interrupted stage and keeps completed stages. If the interrupted tick's command
is still running, wait for it to exit before retrying. Each video records its
progress in `state.json`.

`reel status` reports `stale` when a completed stage's own fingerprint has changed.
It reports `waiting` for completed stages whose upstream outputs are pending.
Before each run, `reel tick` captures the stage declaration, the contents of its
`uses` files, its declared input artifact hashes, and the values of the parameters
it reads in a fingerprint.
A previously completed stage without a fingerprint runs once to record it.
After a rerun, stages that consume unchanged artifact contents can reuse their
existing outputs.

## Run an agent stage

Before its first runnable stage, `reel tick` warns about agent CLI availability
and sign-in, and about missing `ffprobe` for built-in media checks. It looks
ahead only to the next gate and still runs eligible stages. These checks do not
use execution attempts or run a model. OMP has no local sign-in status command,
so tick checks its availability and asks you to verify sign-in separately.
An idle tick does not probe tools; `reel check` still validates configuration only.

Install the CLI for the stage's `agent` and sign in with its subscription account:

- `codex`: `codex login` with ChatGPT.
- `claude`: `claude auth login --claudeai` with a Claude subscription, not Claude Console.
- `agy`: `agy login` with a Google account, not a Google Cloud project. Use Antigravity
  CLI 1.5.28 or newer and find available model slugs with `agy models`. Remove any
  `modelProvider: gemini` override; it selects Gemini API-key mode. If your Antigravity
  policy blocks reads outside its workspace, allow reads only for the declared stage
  inputs and pack files the stage needs. Reel does not override your permission rules.
- `omp` (text cross-review only): sign in with `omp login` and set `agent: omp`
  and `model: openai-codex/gpt-6.2-sol` (or another available `openai-codex` model)
  on the reviewer in the channel's pack copy. Run `reel check` before `reel tick`.
  Reel sends the prompt and staged UTF-8 evidence inline to a fresh, tool-free
  `omp --print --no-session` process. It stages stdout as `review.json` for the
  usual checks. This is not a filesystem sandbox. If OMP exits unsuccessfully,
  check the installed CLI version, subscription login and quota in OMP; Reel
  discards provider diagnostics to keep account details out of stage logs.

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

## Media artifacts

Set `media: true` on every artifact produced by a media stage. Keep scripts and
other text artifacts in separate stages. For a new video, `reel new` adds each
media path and staging to the video's Git ignore rules. After cloning a channel,
run `reel status VIDEO` to see missing media and `reel tick VIDEO` to regenerate it.

For a report generated alongside a clip, set `diagnostic: true` on the report
in `produces`. The report remains required, checked, promoted and listed at the
gate. Regenerating only its contents does not change the clip's approval or
prevent recovery of that approval. Editing the report in place is not a rerun:
restore it or remove the declared output and run `reel tick VIDEO` to regenerate
the pair. If either output changes in place, `reel gate show` blocks approval
and hides the diagnostic listing until the pair matches again. To regenerate
both outputs instead of restoring them, use the displayed revision with
`reel reject VIDEO GATE REVISION --note "Regenerate the pair"`, then run
`reel tick VIDEO`. The regenerated clip needs a new approval.
If the producer itself has changed, the gate is `upcoming` and hides the old
diagnostic. Run `reel tick VIDEO` to regenerate the pair without rejecting it.

By default every output counts toward approval. If you mark a previously
approved output as diagnostic for the first time, run `reel tick VIDEO` and
review the gate again. The set of outputs covered by the revision has changed,
so the same clip may need a new approval.

Use this flag only on a media stage with a direct gate, at least one
non-diagnostic output and no `foreach` or cross-review. G3 does not allow it.
On a storyboard, keep the preview and render list as non-diagnostic outputs:
the owner must approve them before rendering. If a promoted storyboard and
its diagnostic no longer match, `reel tick` waits. Reject without `--item` to
regenerate the pair without redrawing a scene. For a matching storyboard,
use `--item` as usual to request a drawing change.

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

For stages that run once per scene, see [per-item stages](per-item-stages.md).
To pause for human approval, see [gates and cross-review](gates.md).

### Caption presentation in a pack

Packs can opt in to stable phrase captions or timed, non-color-only emphasis
without changing their renderer or adding a gate. See the
[caption presentation guide and runnable examples](../examples/caption-presentation/)
for separate timestamped exports and binding the preview to the final.
