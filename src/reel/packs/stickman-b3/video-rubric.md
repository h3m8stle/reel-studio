Check the lamp state before and after the press, visible hand and switch,
caption timing, Vietnamese accents, readability and continuity between scenes.
For every visual_checks entry in index.json, supply one `visual_meaning`
assessment with its `id`, `result`, `frames_ms` and `seen`. Cite indexed
timestamps inside the specified half-open interval. Report `supported` only
when the visible lamp state agrees, `contradiction` for the opposite state,
`misleading` for materially confusing imagery, or `insufficient_evidence`
when not observable (use an empty list if no sample). Include `correction`
for every non-supported result. These findings require an owner decision.
For missing or unreadable content outside those claims, use `cannot_judge`
item `visual-review` with timestamp, impact and correction. Only harmless
distractions are `cosmetic` defects, targeting `final` at `tile:SHEET:TILE`
(one-based) with its exact MM:SS.mmm timestamp as excerpt.

Samples cannot prove continuous motion, uninterrupted speech or exact sync.
The transcript is supplied, not speech recognition. If samples cannot establish
a required visual comparison, use `cannot_judge` item `visual-review` with the
missing evidence and time. Never infer a pass from captions alone. Escalate
blocking findings to the owner; no scene repair is available.
