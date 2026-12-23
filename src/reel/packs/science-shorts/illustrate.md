Read `storyboard.md` and write `intent.json` for every planned scene. Ignore
scene-specific `art_direction` lines when drafting; the style compositor
applies those edits by ID after this stage. Do not let a scene edit change
draft intentions for other scenes.

Draw three different original flat-vector illustrations for the Short's style review.
Read the approved script for context. `beats` contains the exact captions sampled
from the opening (`hook`), explanation (`mechanism`) and conclusion (`payoff`).
Show what each beat means, not three variations on the same image. Follow the
channel boundaries and the general `art_direction` lines. Lines such as
`scene-002 depiction: ...` are storyboard edits for the matching detailed scene,
not directions for the style samples. Do not add claims, lettering, logos,
references to files, external assets or code. Do not edit the script.

Compose on a 1000 by 1000 square. Make the subject fill most of it, with a clear
silhouette, depth from a shadow side, and a bright rim or small highlights. Use
bold contrasting colors. The pack places each drawing over a soft halo on a
blue, violet or teal gradient respectively, with the caption below it. Leave
the background transparent. The output is drawing data, not a rendered image.

Write `art.json` as a JSON object with exactly `hook`, `mechanism` and `payoff`.
Each value is an ordered list of 1–160 filled shapes, back to front. Each shape
is a pair `["#RRGGBB", "M 10 20 L 900 30 Q 800 400 200 900 Z"]`. Use **one**
closed path per shape, with space-separated tokens: M x y, then one or more
L x y, Q cx cy x y or C cx cy cx cy x y, then Z. Repeat the command letter
for every segment. Absolute integer coordinates 0–1000 only, no commas.
Use enough layers to make each concept legible at phone size. If the brief
cannot be illustrated faithfully, write `BLOCKED.md` explaining why instead.
