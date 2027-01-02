# Produce a science Short or Long

The bundled `science-shorts` pack provides Short and Long pipelines. Choose
`short` or `long` for the standard workflow, or opt in to a
[scene-by-scene storyboard review](#review-every-scene-before-rendering).
Use this guide to validate a wheel installation, draft a sourced script, and
produce and review a Vietnamese video.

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
`packs/science-shorts/pack.yaml` declares `short`, `long`, `short-storyboard`,
and `long-storyboard`.
`reel check` validates declarations; it does not run stages or approve G1.
Only run packs you trust: their commands run on your machine without a sandbox.

Before approving G1, check that the pack fits your [channel](channels.md). All bundled
science pipelines use Vietnamese speech recognition for production. Choose
a different pack if you need another narration language. Fill in
`g1/positioning.yaml` with your actual positioning, including language and
formats. Run `reel g1 show`, review the draft and use
`reel g1 approve REVISION_FROM_SHOW --by "Your name"` with the displayed
revision. Keep the environment active, [sign in to Codex](pipelines.md#run-an-agent-stage)
and write a brief with the topic and what the viewer should learn. Follow
[Short](#run-a-science-short-to-g2) or [Long](#run-a-separate-science-long)
with a separate brief for each. The Vietnamese media stages need a recording,
FFmpeg and the [local speech runtime](#prepare-the-local-speech-runtime).

## Run a science Short to G2

In a channel with an approved G1 that supports sourced science explainers,
save your brief as `brief.md`. Use the [example Short brief](../examples/science-short-brief.md)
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
[research notes](research/short-audience-fit.md) for the rationale.

If you already installed `science-shorts`, review the pack update before
applying it. Updated prompts and rubrics can make existing G2 work stale;
this update is not the append-only legacy migration below. For existing Shorts,
also [update the video's media ignore rules](#keep-short-media-out-of-git-after-a-pack-update).

### Preview Vietnamese narration and style after G2

**Legacy migration only:** Skip this paragraph for videos created with the
bundled 1.0.0 pack. For a schema-v1 Short approved on an older G2-only pack,
back up the channel and keep its original pack. See the [upgrade and rollback
steps](per-item-stages.md#upgrade-an-existing-video).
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

**Optional: generate a take with ElevenLabs.** Run this from the channel root
after the owner approves the exact G2 revision. The installed `science-shorts`
pack must contain `elevenlabs_take.py`. Use a voice and content you are
authorized to use and check [ElevenLabs' terms for generated content](https://help.elevenlabs.io/hc/en-us/articles/13313564601361-Can-I-publish-the-content-I-generate-on-the-platform)
and your plan's charges before opting in. Supply `ELEVENLABS_API_KEY` through
your environment, not on the command line or in a channel file.

```sh
python3 packs/science-shorts/elevenlabs_take.py cold-glass \
  --revision '<approved G2 revision>' --voice-id '<voice ID>' --model-id '<TTS model ID>'
```

The command sends only spoken narration (no claim markers or sources) to the
[official speech endpoint](https://elevenlabs.io/docs/api-reference/text-to-speech/convert).
It uses FFmpeg to make PCM WAV: nonempty and at most 90 seconds for a Short,
150–209 seconds for a Long. Listen against the approved script before using
the printed `recording_sha256` below. The command does not edit the video,
approve a gate, or run a stage; `reel tick` never calls ElevenLabs.

Keep `$REEL_RECORDINGS/.elevenlabs` with your takes. The same approved script,
revision, voice, and model reuse the verified WAV without the API key or a new
charge. If saving a verified WAV was interrupted, fix the recording-store
problem and rerun the same command to finish saving the retained take without
resynthesizing it. Restore changed or missing cached files from backup rather
than deleting the receipt. A failed or interrupted provider request is not
automatically retried and may already have been charged; check your usage
before rerunning it. Self-recorded takes still use the same intake.

In `videos/cold-glass/video.yaml`, keep the pipeline and set these parameters
under a single `params` key. Use the printed lowercase digest. Never overwrite a
take in place: copy a new recording under its own digest and update the parameter.

```yaml
params:
  recording_sha256: "<digest>"
  art_direction: ""
```

For `short` and `short-storyboard`, add `caption_style: kinetic` under this
video's `params` to preview restrained, speech-timed emphasis. Omit it or set
`caption_style: plain` for the original still captions. Changing only this
setting keeps G2, the recording, the transcription plan and SRT. Review the
new style before rendering. The normal checks on the finished audio still run.

Open the three kinetic SVGs in a browser to watch each sample loop at its
scene timing. The final uses the same caption images and frame intervals from
`style/presentation.json`. A phrase may stay quiet; an accent needs measured
speech for every word it covers. If timing is missing, inspect
`plan/alignment.json` and the take. Reel won't estimate an accent or silently
switch styles. Like final rendering, kinetic preview requires macOS AppKit.

Run `reel tick cold-glass`, then `reel gate show cold-glass style`. Fix missing
files or a wrong runtime before retrying: command failures use the retry budget.
The gate shows the ordered storyboard and lists three style stills. On macOS,
open the matching take and full subtitles from the channel root:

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
- For Shorts, `plan/captions.srt` keeps the original words and cue times.
  The cards in `plan/scenes.json` can wrap differently and stay on screen
  across a drawing change to keep a phrase like `mặt ngoài` together.
  Cards target 24 characters per row and allow up to 26 to keep a phrase
  intact. Accents count the same whether composed or decomposed; the
  original spelling stays in the export. If two rows cannot hold the required
  whole cues, planning stops and names the affected scenes. Review the
  phrasing and recording rather than editing the SRT to force a fit.
  The storyboard lists absolute scene and caption frames at 30 fps, with
  the last frame excluded. Check the full storyboard for awkward breaks
  and the final video for pacing. If the installed caption code changes,
  tick again to revalidate the plan and preview before rendering.
- Check the ordered beats in `plan/scenes.json`. Codex draws three samples
  from the script and `plan/beats.json` without receiving the recording.
  Open `style/hook.svg`, `style/mechanism.svg` and `style/payoff.svg` in a
  browser. Check the explanation, contrast and Vietnamese captions at phone size.
  The style revision covers the take and full timing plan as well as these frames.
- Read the storyboard in `reel gate show cold-glass style --full-content`.
  Check each depiction, focus and takeaway beside its caption and scene
  time. The storyboard does not change the approved narration or timing.
- To correct a scene before drawing, use a YAML literal block (`|`) for the
  existing `art_direction` string in `video.yaml`. Keep general art direction
  and each scene edit on separate lines. You can edit `depiction`, `focus` or
  `takeaway`. Tick again: changing `art_direction` can regenerate the
  illustrations and draft intent. Review the full new style revision before
  approving. The compositor applies each explicit edit only to its matching
  drawing.

  ```yaml
  art_direction: |
    Keep the silhouette clear.
    scene-002 depiction: Show vapor meeting the outside wall of the glass.
  ```

  Updating the pack keeps the same stages for existing v2 Shorts. If the
  changed illustration or style output makes a pending or approved style
  revision stale, tick and review the regenerated style before drawing.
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
−12 ±1 LUFS, true peak at most −1 dBTP and no abnormal silence. It must also
have one picture track, excluding cover images, with decodable frames covering
the presentation without gaps. Reel checks picture coverage and compares
speech decoded from the MP4 with G2 before promotion and again when extracting
review evidence. Missing, uncertain or different words block the run even when
the subtitles are correct. Check the reported word against the recording;
the local recognizer can reject a correct take.

Recognition runs without script or caption hints. On a Short, assembly and
evidence extraction can reuse previously verified recognition only when the
decoded audio, approved script and local recognizer match exactly. If the
receipt is missing or no longer matches, Reel recognizes the audio again.
On macOS Reel also checks the non-system native libraries reported by dyld.
Both speech subprocesses start with the same fixed environment, without
inherited loader overrides. If the library identity is unavailable, or the
images observed after recognition differ from the probe's, the result is
checked normally but cannot seed speech reuse.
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

### Keep Short media out of Git after a pack update

`reel new` adds the media rules for new videos. A pack update does not change
an existing video's `.gitignore`. Before ticking an existing `short` or
`short-storyboard` with the updated pack, append these lines to that video's
`.gitignore` if they are missing. Keep your existing rules.

```gitignore
/artifacts/style/presentation.json
/artifacts/extract/speech.json
```

For `short-storyboard` only, also append `/artifacts/collect-scenes/storyboard.html`.
The HTML can contain embedded caption images. Keep
`artifacts/collect-scenes/render.json` tracked: it is the render list covered
by the same storyboard approval.

If Git already tracks any of these media files, ignoring them is not enough.
For each tracked media path, run `git rm --cached --` with that path from the
channel root. For example:

```sh
git rm --cached -- videos/cold-glass/artifacts/collect-scenes/storyboard.html
```

This removes the file from Git's index without deleting the local copy.
Commit the updated `.gitignore` and the index removals. Do not edit
`state.json` or remove the render list.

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
150–210 seconds inclusive, and the same audio quality and picture coverage as
Short. The same decoded speech comparison and independent review apply; inspect all
numbered contact sheets, not just the first. Channel checks target artifact
keys: use `artifact: long-final` for Long, not `artifact: final` (Short).
Declare a check for each key if both formats need it.

## Review every scene before rendering

Opt in when creating a new video. The standard `science-shorts.short` and
`science-shorts.long` pipelines are unchanged; updating a pack does not switch
existing videos to storyboard review. Run the corresponding Short or Long
workflow from the sections above, substituting one of these `reel new` commands:

```sh
reel new cold-glass --pipeline science-shorts.short-storyboard --brief brief.md
reel new dew --pipeline science-shorts.long-storyboard --brief long-brief.md
```

The `style` gate still reviews three sample frames before drawing. Approve it
and run `reel tick cold-glass` (or `dew`). Reel draws every scene and then waits
at `storyboard`, before rendering any clips for that revision. From the
channel root:

```sh
reel gate show cold-glass storyboard --no-content
open videos/cold-glass/artifacts/collect-scenes/storyboard.html
```

Open the local HTML file in a browser (`open` on macOS). It shows every scene
in render order, with its ID, artwork, caption and absolute scene and caption
ranges from the 30 fps render timeline. Inspect whether the drawings explain
the right ideas in order. With `kinetic`, each Short illustration loops its
checked captions. Other styles show stills with text alongside. There is no
audio or continuous playback. The revision binds both the preview and the
render list; changes to scene order, timing, captions or artwork require new
approval before rendering.

If just one drawing needs correction, use the revision from `gate show` and
the scene's ID in `draw[ID]`:

```sh
reel reject cold-glass storyboard REVISION_FROM_SHOW \
  --item 'draw[scene-002]' --note 'Show vapor meeting the outside wall of the glass.'
reel tick cold-glass
```

This schedules only that drawing for repair, not the other drawings or the
approved script, recording, timing or style. Show the gate again and open the
refreshed preview. Approve its current revision to allow rendering, then tick:

```sh
reel approve cold-glass storyboard REVISION_FROM_SHOW
reel tick cold-glass
```

If the G3 reviewer later sends a drawing back for repair, the prior storyboard
approval is archived. Reel stops before rendering the repaired revision; show
the gate again, open the refreshed preview and approve its new revision before
continuing. G3 still requires watching and listening to the finished MP4.
