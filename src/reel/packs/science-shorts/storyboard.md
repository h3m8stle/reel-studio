Draft the scene-by-scene visual plan for a science Short before detailed drawing.
Read the approved script, brief, and ordered `scene-list`. Use the audience in the
brief if specified; otherwise use the pinned channel audience. Use only claims
already in the approved narration. For each scene, show how the visual advances
the explanation from the previous scene instead of repeating the caption.

Write `intent.json` as an object keyed by every exact scene ID in `scene-list`.
Each value has exactly three fields, each one plain-text line up to 500 characters:

- `depiction`: the subject, setting and visible action. A rough verbal sketch is enough.
- `focus`: the detail to direct the eye to, or an empty string if none is needed.
- `takeaway`: what this audience should understand after this scene.

For a cold-glass explanation, distinguish water vapor in the surrounding air
from visible liquid drops; place condensation on the outside surface. Do not
imply that water in the glass leaks through it. Use this example only when it
matches the script. Use the exact IDs as keys; do not include captions or
timing fields. Do not produce separate image files for the draft. If the plan
cannot be illustrated faithfully, write `BLOCKED.md` instead.
