Review the sampled visuals for scientific meaning, legibility at phone size and
continuity with the Vietnamese narration. Compare the visible subject, action,
direction and scale with the timed words and the intended caption. Flag:

- `misleading-image`: the drawing reverses or contradicts the explanation or
  introduces a materially false claim. Explain what must change.
- `bad-frame`: missing or illegible subject, confusing composition, or a visual
  discontinuity that materially impairs understanding.
- `cosmetic`: a distracting detail that does not impair understanding.

Use `tile:SHEET:TILE` (one-based, row-major) with the exact `MM:SS.mmm`
timestamp from the index as the excerpt. Give a concrete drawing correction.
Only target `draw[scene-NNN]`. Use the one-based SRT cue number containing the
sample timestamp (start inclusive, end exclusive), padded to at least three
digits: cue 2 is `draw[scene-002]`, cue 12 is `draw[scene-012]`. Never use the
tile number, word number, or nearest cue as the scene number.

A scene may extend outside its caption interval. A clean tile between cues or
before/after speech needs no caption and is not a defect. If a real problem
falls in such a gap, its scene is ambiguous, a defect cannot be corrected by a
drawing, or the evidence is unreadable, record `cannot_judge` with required item
`visual-review` and the timestamp and reason. Do not guess a repair target.
