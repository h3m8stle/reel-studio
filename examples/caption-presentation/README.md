# Opt-in caption presentation

Any pack can import `CaptionTrack` and `CaptionRevisionInputs` from the installed
`reel.captions` module. No renderer, gate, or channel file format changes to opt in.
Packs that do not call this contract keep their existing behavior.

1. Declare the original `source` as ordered, non-overlapping timed text cues.
   The pack decides what it says and where semantic units belong. Each entry in
   `groups` consumes the next `cue_count` cues, holds the resulting phrase from
   the first onset to the last offset, and optionally breaks the text into
   lines. `joiner` controls how adjacent source lines/cues are joined (`" "` or
   `""`). Choose `breaks` as zero-based code-point cuts in that joined text.
   Declare meaning units with `protected` spans (`start` inclusive, `end`
   exclusive): a break may not split them. The plan must cover every cue and
   cannot insert, substitute, or omit words. See [`sample.json`](sample.json),
   which starts from the same badly broken cues as [`before.json`](before.json).
2. A group may declare keyword `targets` with the same offsets, plus checked
   `start_ms`, `end_ms`, and `trusted: true`. Estimated, missing, conflicting,
   or out-of-phrase times leave the whole phrase stable. Use intact grapheme
   boundaries. No language, character budget, font, or safe area is inferred
   by the harness; the pack chooses them for its voice, content, and destination.
3. Both command stages build `track.present(style, inputs=revision_inputs)`.
   `style` is `stable` or `emphasis`; `CaptionRevisionInputs` requires separate
   SHA-256 identities for the layout/style, actual speech, and renderer recipe
   (include any visual assets or settings that change its output). List those
   inputs in `needs`, `params`, or `uses`, so `reel tick` can refresh a stale
   preview. Draw every line throughout each visual cue; add a non-color signal
   to the selected range without hiding or moving the rest of the text.
4. After producing the preview in staging, call
   `presentation.record_preview(media, stamp)`. Declare the preview artifact as
   a `needs` input to the final stage and call
   `presentation.verify_preview(media, stamp)` before using it. This checks the
   strict stamp, current caption revision, and actual preview bytes. A pack that
   renders again should use the verified presentation recipe; these examples
   stream-copy the verified media without re-encoding and embed the same
   revision in the final MP4. Packs can put a preview in their existing owner
   review flow; the helper does not create a style gate.
5. Export `track.to_srt()` or serialize `track.phrases` with the pack's chosen
   timed-text writer, not the visual `presentation.cues`. Make the caption
   export an input to the final stage so an existing G3 evidence command can
   use `reel.video_evidence.extract_evidence` with the final and its ancestors.

## Install and run the two examples

The examples live in this checkout; only the reusable contract ships in the
wheel. Both examples install independently into a channel with the same command.
The portrait pack draws with AppKit; the landscape pack emits SVG and
rasterizes with `sips`. Each owns its frame, layout, artwork, and artifacts.

Run from the repository root in an environment with the reel wheel installed
(or activate this checkout's `.venv` after `uv sync`). Use macOS with FFmpeg
(`ffmpeg`, `ffprobe`, `libx264`), AppKit (`osascript`), and `sips`. The optional
narration recipe below uses the Linh system voice; if it is unavailable,
supply a matching WAV as the last argument to `install.py` instead.
The automated tests use deterministic PCM, not a system voice.

```sh
examples="$PWD/examples/caption-presentation"
positioning="$PWD/examples/demo-positioning.yaml"
work=$(mktemp -d)
python3 "$examples/sample_voice.py" "$work/voice.wav"
reel init "$work/channel"
cd "$work/channel"
cp "$positioning" g1/positioning.yaml
reel g1 approve "$(shasum -a 256 g1/positioning.yaml | cut -d ' ' -f 1)" --by 'Example owner'
for pack in caption-portrait caption-landscape; do
  python3 "$examples/install.py" "$work/channel" "$pack" "$work/voice.wav"
  reel check
  reel new "$pack" --pipeline "$pack.sample" --brief "$examples/sample.json"
  reel tick "$pack"
done
```

| Pack | Preview | Final | Complete caption export |
| --- | --- | --- | --- |
| `caption-portrait` (9:16) | `preview/review/preview.mp4` | `final/short.mp4` | `captions/short.srt` |
| `caption-landscape` (16:9) | `screening/screen/preview.mp4` | `release/feature.mp4` | `dialogue/dialogue.srt` |

Paths are relative to `videos/<pack>/artifacts/`. The portrait pipeline uses
`plain` (stable phrases) when a video omits `caption_style`. To compare with
the existing static emphasis, create another video on the same pipeline:

```sh
reel new emphasized --pipeline caption-portrait.sample --brief "$examples/sample.json"
```

Add this to `videos/emphasized/video.yaml`, leaving `pipeline` unchanged:

```yaml
params:
  caption_style: emphasis
```

Run `reel tick emphasized`. Changing this selection rerenders only that video's
preview and final; its caption export and voice stay the same. The landscape
sample still takes its style from `packs/caption-landscape/wide.json`. Compare
`caption_revision` in the preview folder's `revision.json` with the final MP4's
`comment` tag:

```sh
ffprobe -v error -show_entries format_tags=comment -of default=nw=1:nk=1 \
  videos/caption-portrait/artifacts/final/short.mp4
```

For a synthetic before comparison, start a separate portrait video with
`--brief "$examples/before.json"` and the same pack and voice. At 1.8 s and
2.8 s, check that the whole opening no longer changes to the orphan card; at
11.4 s check that `không khí` stays on one line and is underlined only in the
timed style. These samples are not the production Short. On the actual final,
check Vietnamese marks, reading speed, and contrast with and without sound at
normal speed. On the target phone and posting interface, check overlays and
whether the captions cover the subject. Matching revisions do not certify
those editorial checks.
