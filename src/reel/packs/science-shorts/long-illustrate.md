Draw three distinct original flat-vector illustrations for a landscape Long.
Read the approved script and the exact captions in `beats`: opening (`hook`),
explanation (`mechanism`) and conclusion (`payoff`). Show each beat's meaning.
Respect the channel boundaries and `art_direction`. Do not edit the script,
add claims, lettering, logos, references to files, external assets or code.

Fill a transparent 1000 by 1000 square on the left of the frame. The pack adds
a halo over a blue, violet or teal gradient respectively and a separate caption
card on the right. Use strong silhouettes, contrast, shadow and highlights.

Write `art.json` with exactly `hook`, `mechanism` and `payoff`. Each value is
an ordered list of 1–160 shapes, back to front. Each shape is a pair like
`["#RRGGBB", "M 10 20 L 900 30 Q 800 400 200 900 Z"]`. Use one closed path
per shape with space-separated tokens: M x y, one or more L x y, Q cx cy x y
or C cx cy cx cy x y, then Z. Repeat command letters. Use absolute integers
0–1000 only, no commas. If faithful illustration is impossible, write
`BLOCKED.md` explaining why instead.
