# Shorts and Longs share one scene model

A Long is assembled from scenes, and a Short is made the same way with fewer scenes.
Pack pipelines share one shape: write the script and scene list, gate it, make each
scene, assemble, check, gate the final. Packs therefore produce scenes rather than a
whole video in one agent run. This costs a one-time conversion of each existing kit,
which today renders a whole Short in one agent session, but lets a failed scene be
redone alone and lets a Long reuse the Short's machinery. Making a Short and a Long
from the same topic is a later extension (phase v2).

## Note (2026-12-05)

Packs for narrated videos share this shape. A pack may declare more stages and gates
around it: `science-shorts` adds `sources`, `voice`, `plan` and a `style` stage with its
own gate before the scenes. The frame of a video (9:16 or 16:9) is a pack parameter, not
part of the shape, though a pack's renderer has to support it. The core only commits to a
graph of stages and artifacts; scenes are a convention of such packs, and a pack that
makes a seven-second loop or a rendered ad need not use them.
