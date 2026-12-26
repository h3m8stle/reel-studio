# Stickman B3 action preview

This experimental pack animates **one** original shot: a person presses a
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

Use `reel gate show lamp style` to find the `clip` bundle and review revision.
Play its `preview.mp4` at normal speed with sound. Check the approach, hand
contact, lighting change and release against speech. The blocking check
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
A version change makes the preview stale even if the brief is unchanged.
The picture and audio must start within one frame of zero and of each other.

For the real renderer test,
run `REEL_TEST_B3=1 uv run pytest tests/test_stickman_b3.py` from the repo
with `NODE_PATH` set as above.

`b3-graphics.mjs` is copied (one trailing blank line removed) from [Stickman Video Director, fe587eb](https://github.com/doorlessai/stickman-video-director/blob/fe587eb7ffb79d36af65e1d264fb1878eefe3f0a/skills/directing-stickman-videos/scripts/b3-graphics.mjs).
See `LICENSE-B3` for the upstream MIT notice. No example footage, voices,
fonts or other upstream assets are bundled.
