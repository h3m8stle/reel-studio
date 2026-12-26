# Stickman B3

## Single-scene preview

The `preview` pipeline animates **one** original scene: a person presses a
switch and the lamp lights up. It uses the B3 drawing and keyframe engine,
not Autopilot, a text-to-video model, or a full Retro TV treatment. It does
not generate narration or infer timing. The only gate is `style`; this clip
cannot be handed off as a G3 final.

Use Node 20+, FFmpeg with libx264 and AAC, ffprobe and Python 3.12. Install
Canvas outside the channel and pack. Rendering then works offline.

```sh
export B3_HOME="$HOME/.local/share/reel/b3"
npm install --prefix "$B3_HOME" --ignore-scripts --save-exact @napi-rs/canvas@0.1.100
export NODE_PATH="$B3_HOME/node_modules"
export REEL_RECORDINGS="$HOME/Recordings"
```

In a channel with an approved G1, supply a local 2–10 second, 16-bit PCM
WAV (mono or stereo, 8–48 kHz, at most 5 MB). Use the same content-addressed
recording convention as `science-shorts`. Set `press_ms` from the recording
in milliseconds, leaving at least 500 ms on either side. Contact is the first
frame at or after that time. The recording digest and cue in the JSON brief
are fingerprinted. For example, with a three-second `take.wav`:

```sh
mkdir -p "$REEL_RECORDINGS"
digest=$(shasum -a 256 take.wav | cut -d' ' -f1)
cp take.wav "$REEL_RECORDINGS/$digest.wav"
printf '{"recording_sha256":"%s","press_ms":1400}\n' "$digest" > lamp.md
reel pack add stickman-b3
reel new lamp --pipeline stickman-b3.preview --brief lamp.md
reel check
reel tick lamp
reel status lamp
```

Omit `caption_cues` for a preview without captions. To show two captions on
the same scene and recording, replace the `printf` line above with:

```sh
cat > lamp.md <<EOF
{
  "recording_sha256": "$digest",
  "press_ms": 1400,
  "caption_cues": [
    {"start_ms": 117, "end_ms": 1257, "text": "Đưa tay về phía công tắc."},
    {"start_ms": 1257, "end_ms": 2820, "text": "Ấn công tắc,\nđèn sáng lên."}
  ]
}
EOF
```

Caption times are integer milliseconds on the recording clock. Each cue is
visible from the first frame at or after its start until the first frame at
or after its end (exclusive). List cues in start-time order. Cues can touch
or leave a gap, but cannot overlap, extend beyond the recording, or have
no visible frame. Use one or two short lines; `\n` marks a line break.
Captioned previews pin a font file with Vietnamese glyphs. The defaults are
Arial Bold from the macOS supplemental fonts directory, or DejaVu Sans Bold
and Noto Sans Bold from their standard `/usr/share/fonts/truetype` directories.
If those files are absent or you want a different font, set `REEL_B3_FONT`
to an absolute `.ttf` or `.otf` file outside the channel. No fonts ship with
the pack. Captions use only the selected file, not the system family search.

Use `reel gate show lamp style` to find the `clip` bundle and review revision.
Play its `preview.mp4` at normal speed with sound. Check the approach, hand
contact, lighting change and release against speech. Check that the captions
appear in order with legible Vietnamese accents and that the action does not
restart when the text changes. The blocking check
validates the encoded clip before promotion and checks the exact bundle
being approved if its previous check result no longer applies. Do not infer
approval from a successful encode.

The bundle's `scene.json` is a pack-local handoff. Version 1 has one stable
scene ID (`scene-001`), which is also the scene to edit. Frame numbers are
zero-based on the recording clock at the given `fps`: `start_frame` is
inclusive, `end_frame` is exclusive, and `contact_frame` is the first frame
at or after `inputs.press_ms`. `scene.clip` is relative to the bundle and
`scene.clip_sha256` binds those coordinates to the exact MP4. The gate
revision includes this metadata, so a changed cue needs review even when it
rounds to the same frame and leaves the MP4 unchanged.
`inputs.duration_ms` is the recording length rounded down to milliseconds.
The renderer pins the verified WAV's SHA-256, sample count and sample rate
in the MP4 comment. The blocking check uses that clock to verify the scene
length and each cue's half-open `on`/`off` frame range without reopening the
WAV. Only clips from the original pre-caption renderer without this pin can
omit both `duration_ms` and `caption_cues`. Cue count does not change the scene ID, and
changing the text does not change the motion or narration.

The style gate also lists `action-evidence`. Open its `report.json` and match
`video_sha256` to `scene.clip_sha256` before using a finding. Findings give a
reason, subject, frame and time in milliseconds when known, plus a relative
PNG path when the matching decoded picture is available. Use these to locate
the action at approach, contact or release, then watch it with sound at 1×.
The report checks the hand throughout the reach and release, including the
four-frame hold after contact. It checks the switch and lamp at the three
poses and during the hold. The lamp may stay lit after contact; changing
text or TV noise is not evidence that the hand moved.
The ground line lets the review distinguish a modest camera translation from
hand movement. If the reference cannot be located, it reports insufficient
evidence rather than treating camera motion as proof of action.
Warnings and insufficient evidence are advisory: they neither change a scene
nor make a gate decision. A new render replaces the report and its images.

For a video created before this diagnostic was added, add
`/artifacts/preview/action-evidence` to that video's `.gitignore` before ticking
with the updated pack. New videos get the rule automatically.

`build` records the renderer source hashes, upstream B3 revision, Python
and FFmpeg versions, and the Node and Canvas versions used for the render.
Before reuse, Reel checks Python, FFmpeg and Node versions and reads the
Canvas version from the standalone `package.json` as data. Set `NODE_PATH`
to one absolute `node_modules` directory outside the channel for rendering,
status and review. Rendering loads that same installation by absolute path.
Relative `PATH` entries are interpreted from the channel's `packs/stickman-b3`
directory. Keep Node, FFmpeg and ffprobe outside the channel. Their absolute
entry points are used even when encoding or checking in a different directory.
The runtime probe reads the selected font as data without loading Canvas or
channel JavaScript. Its filename and content hash are fingerprinted before
rendering and recorded for captioned output as `build.runtime.caption_font`
and `build.runtime.caption_font_sha256`. Changing the font makes captioned
previews stale. If the staged font differs from the one Reel fingerprinted,
the render stops before drawing and keeps the previous preview. With no
cues, Reel ignores the font, even if `REEL_B3_FONT`
points to a missing file.
The picture and audio must start within one frame of zero and of each other.

## Narrated Short

`stickman-b3.short` is a separate vertical pipeline for an on/off switch
explanation. Use the runtime above, with the installed Reel environment on
`PATH` (including `python3`) and Codex configured for independent reviews.
Review runs use your configured account. Do not run them without authorization.
Use only a recording you can use and an accurate timed transcript. No speech
or music is generated. The Short accepts 12–60 seconds of the same PCM format,
up to 12 MB, under its SHA-256 filename.

For a 16-second recording, replace the digest and adapt the words and
timings to the actual take in `short.md`:

```json
{
  "recording_sha256": "<lowercase SHA-256 of the WAV>",
  "difficult_scene": "disconnect",
  "scenes": [
    {"id": "connect", "end_ms": 10500, "press_ms": 5100, "action": "on"},
    {"id": "disconnect", "end_ms": 16000, "press_ms": 13200, "action": "off"}
  ],
  "caption_cues": [
    {"start_ms": 0, "end_ms": 4800, "text": "Vì sao đèn sáng?"},
    {"start_ms": 4800, "end_ms": 10200, "text": "Đóng mạch, đèn sáng."},
    {"start_ms": 10800, "end_ms": 15700, "text": "Ngắt mạch, đèn tắt."}
  ]
}
```

All times are absolute milliseconds. Each scene starts at the previous end
(the first at zero); end the last at the WAV duration rounded down to whole
milliseconds. Use distinct IDs, a 10–20 second opening hook and a different
scene for the difficult action. Each scene needs at least two seconds, 500 ms
either side of contact and one or more cues entirely inside it. Use `on` to
light the lamp or `off` to extinguish it. These are separate demonstrations;
choose the sequence to match what the audience should see at each cut.

```sh
reel new circuit --pipeline stickman-b3.short --brief short.md
reel check
reel tick circuit
reel status circuit
reel gate show circuit g2
```

Only the owner decides each revision. After each approval, run `reel tick
circuit` again and inspect the next gate with `reel gate show circuit GATE`.

1. `g2`: compare the reviewed `script.json` transcript, actions and timing
   with the recording. Correct the video's `brief.md` to change the plan.
2. `style`: play **both** `hook.mp4` and `difficult.mp4` with sound. Check
   the cut, contact, caption boundaries and legibility. `scenes.json` maps
   IDs to half-open global frame ranges, sample hashes and local cue frames.
   Neither this decision nor the standalone preview approves a final.
3. `g3`: the approved sample pictures and remaining clips are joined in scene
   order with a single encode of the original recording. Compare the final
   SHA-256 with `evidence/index.json` and the independent review. The reviewer
   sees sampled images and the supplied transcript, not continuous audio.
   Check the before/after lamp findings for each scene. Missing samples
   require an owner decision, not an automatic pass or another render.
   The displayed 0–10 second interval is an opening reference only. Watch
   and listen to the **entire** exact MP4 at 1× on a phone, including every cut.
   Record the actual result (`pass`, `finding` or `unavailable`) separately:

   ```sh
   reel gate show circuit g3
   reel gate playback circuit PLAYBACK_REVISION short RESULT --reason "What I observed"
   reel gate show circuit g3
   ```

   Use `Playback revision` for the receipt and `Revision` for the decision.
   Playback never resolves an `insufficient evidence` finding. If a change
   is needed, run `reel reject circuit g3 REVISION --note "What must change"`.
   If the owner explicitly accepts the outstanding findings after inspection,
   the command is:

   ```sh
   reel approve circuit g3 REVISION --accept-defects --reason "Why I accept the remaining findings"
   ```

   Without open findings use `reel approve circuit g3 REVISION`. Never reuse
   a receipt for another playback revision. There is no automatic scene repair.
   Only a current approved G3 can be handed off.

## Tests and attribution

For the real renderer tests,
run `REEL_TEST_B3=1 uv run pytest tests/test_stickman_b3.py tests/test_b3_short.py` from the repo
with `NODE_PATH` set as above.

`b3-graphics.mjs` is copied (one trailing blank line removed) from [Stickman Video Director, fe587eb](https://github.com/doorlessai/stickman-video-director/blob/fe587eb7ffb79d36af65e1d264fb1878eefe3f0a/skills/directing-stickman-videos/scripts/b3-graphics.mjs).
See `LICENSE-B3` for the upstream MIT notice. No example footage, voices,
fonts or other upstream assets are bundled.
