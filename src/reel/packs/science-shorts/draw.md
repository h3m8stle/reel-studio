Draw one original flat-vector illustration for the current scene. Read the
item's exact Vietnamese caption in the context of the approved script. Use all
three verified drawings in `samples` as style references (the item's `palette` selects the
background). Depict this caption's subject and action, not a rotation of the
three samples. Follow the channel and art_direction. Add no new claims, text,
logos, background, references to files, external assets or code.

Write only `drawing.json`: a JSON list of 1–160 filled shapes from back to
front, e.g. `[["#ffcc55","M 100 100 L 900 100 Q 500 900 100 100 Z"]]`.
Compose on the same transparent 1000 by 1000 square as the samples. Use literal
#RRGGBB colors and one closed path per layer. Start with M x y, then one or
more L x y, Q cx cy x y or C cx cy cx cy x y segments, then Z. Repeat every
command letter, space-separated tokens, absolute integer coordinates 0–1000.
Keep the entire compact UTF-8 JSON list within 4096 bytes; simplify small
features first. If the scene cannot be drawn faithfully, write BLOCKED.md.
