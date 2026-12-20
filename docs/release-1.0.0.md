# Reel 1.0.0 release notes

**Candidate, not a published release.** [Install the wheel](science-production.md#getting-started-from-the-wheel)
for a single-user macOS kit with `science-shorts.short` (portrait, up to
90 seconds) and `science-shorts.long` (landscape, 150–210 seconds).
Each takes its own brief through sourced scripting, G2 approval, recorded
narration, a style gate, per-scene production, assembly and G3 approval.
Review the actual final: passing file checks does not establish editorial quality.
`reel handoff` records the approved file's hash. It does not post the video.
Posting, analytics and G4 are [outside v1](https://github.com/h3m8stle/reel-studio/issues/10#issuecomment-7627316733).

Installing the kit does not update channel copies. Before updating, commit the
channel's pack, install digest, G1 records, text artifacts, `video.yaml`
and `state.json`. Back up
recordings and ignored media separately. Rehearse `reel pack update science-shorts`
on a copy: it can **apply** the diff, and shared tool changes can invalidate
work on an existing Short. Run `reel check` and inspect `reel status VIDEO`
before continuing. Keep the original channel intact for rollback.

## Accepted production trials, before this candidate

Both finals were approved under delegated authority as fit to post, with no accepted defects.
Neither was posted. The [accepted sequence](https://github.com/h3m8stle/reel-studio/issues/15#issuecomment-7841943246)
used the same series, harness and pack family, **not the same channel directory**.
The Long used a fresh installation to preserve the approved Short. The linked
records identify the revisions; these are not renders from the 1.0.0 wheel.

| Trial, in order | Production evidence | Approved MP4 SHA-256 |
| --- | --- | --- |
| Short `ly-nuoc-lanh`, 1080×1920, 26.70 s | [G1][short-g1] · [brief and pack][59] · [G2][short-g2] · [style][short-style] · [14 scenes and G3][short-g3] | `be279ee678fd46e822c2c376cbfeaa63e16d78ea37483d7fb31cb0f688aa6a27` |
| Long `phong-trong`, 1920×1080, 171.833 s | [G1, brief and pack][long-g1] · [G2][long-g2] · [style][long-style] · [77 scenes and G3][long-g3] | `aac77c269ca8cf9480083263ddc8395c9b8630116c7170e7f494b8f5a8c5373b` |

The [first Long](https://github.com/h3m8stle/reel-studio/issues/97) passed all
five file checks but failed visual review. [Eight repaired scenes][repair]
cleared re-review; all 138 unaffected drawing and clip files retained their
hashes. Only the corrected final counts. Audio evidence for both trials came
from decoding, measurement and speech recognition, not direct listening.
The [Short handoff][59] did not measure owner editing time; the approvals do
not establish total labour or incremental cost.

## Acceptance map

Numbers below follow the Definition of done checkboxes in the [PRD #9][9],
[v1 spec #15][15] and [G1 spec #31][31]. Links identify implementation or
trial evidence, not a claim that checks passed on a particular candidate.

| #9 | #15 | Evidence |
| --- | --- | --- |
| 5 and channel initialization in 1 | 1 | [Git channel and pipeline][28], [pack add/update, diff and local edit protection][41], [shared versioned dependency cache][76]. |
| 1–2 | 2 | Trials above, Short before Long. [Style][86], [foreach scenes][89], [assembly and final checks][91], [Long][93], [decoded audio][90] and [Vietnamese speech][94]. |
| — | 3 | [Graph and declared inputs][28], [pack and channel checks][40], [agent media restrictions][45], [missing or invalid outputs stay in staging][53]. |
| 3 | 4 | [Pre-run fingerprints, parameters, `uses` and same-hash reuse][43], [per-item retry][58], [scene repairs][95]. Check definitions and channel identity do not invalidate stage fingerprints. |
| — | 5 | [Manual edits, blocking rechecks, gate decisions and stage guard][42], [rejected output and feedback][45], [repair retries][62]. |
| 4 | 6 | [Short SIGINT during planning][resume-short] preserved voice and earlier work; [Long resumed scene 007][resume-long] with six matching drawing hashes. Separately: [bounded retries][28], [clone and regenerate missing media][44], [item recovery][58]. |
| 6 | 7 | [Real Codex before Short][45]. [Claude Code and Antigravity text stages][72] predate Short acceptance; require separate post-Short runs of both on the candidate. Text success does not prove media review. |
| 7 | 8 | [Different agent or model, at most five reviews][52], [script before G2][54], [video before G3][60]. See [Short fixes][short-g3] and [Long re-review][repair]. |
| 8 | 9 | [Short][95] and [Long][96] regressions; see candidate checks below. |

| #31 | Evidence |
| --- | --- |
| 1 | [Pack-free G1 and required fields][39], [owner validation][63], [real Short-only approval with limited research][short-g1]. |
| 2 | [Unapproved runs blocked, independent draft, active revision pinned at creation][39]. The [earlier wheel rehearsal][rehearsal] is not candidate verification. |
| 3 | [Brief, G1 defaults and pack trial][59], then both G2-to-G3 records above. [Separate Long positioning][long-g1] explicitly covers both formats. **Open evidence gap (#31 story 10):** total review and editing time and incremental trial cost are unverified. |
| 4 | [Pinned retries and rejections][34], [explicit switch and approval history][77], [hold an affected video, clear another and verify handoff][80]. |
| 5 | [Failed checks block promotion][40]. [Pack updates][41] rely on owner commits for history, not just the installed digest. [Fingerprints][43] scope reruns; recheck affected requirements and compare both committed pack versions. |
| 6 | [Roadmap #10][10], [#9][9] and [#15][15] include G1 and Short first. [ADR-0014][34] supersedes ADR-0011 on retry before the switch implementation. [ADR-0015](adr/0015-store-g1-approvals-and-pin-video-state.md) defines the pin, not a live read of `channel.md`. |
| 7 | [G1][39], [switch][77] and [two-video boundary regressions][80]; see candidate checks below. |

## Candidate checks

Use [#71](https://github.com/h3m8stle/reel-studio/issues/71) and its linked PR
for results tied to the exact commit and wheel. Require `uv run pytest`,
`uv run ruff check .`, `uv run mypy`, `uv build --wheel`, a clean install,
version and both pipelines. Track installed-wheel recovery, G1 and pack history,
and the two live text stages separately. Local macOS results do not establish
hosted CI or Linux success. The [previous checkpoint](https://github.com/h3m8stle/reel-studio/issues/10#issuecomment-7842018295)
applies to the base only.

[9]: https://github.com/h3m8stle/reel-studio/issues/9
[10]: https://github.com/h3m8stle/reel-studio/issues/10
[15]: https://github.com/h3m8stle/reel-studio/issues/15
[31]: https://github.com/h3m8stle/reel-studio/issues/31
[short-g1]: https://github.com/h3m8stle/reel-studio/issues/47#issuecomment-7670153497
[short-g2]: https://github.com/h3m8stle/reel-studio/issues/46#issuecomment-7536380213
[short-style]: https://github.com/h3m8stle/reel-studio/issues/26#issuecomment-7771202450
[short-g3]: https://github.com/h3m8stle/reel-studio/issues/26#issuecomment-7772164595
[long-g1]: https://github.com/h3m8stle/reel-studio/issues/27#issuecomment-7773098910
[long-g2]: https://github.com/h3m8stle/reel-studio/issues/27#issuecomment-7790773215
[long-style]: https://github.com/h3m8stle/reel-studio/issues/27#issuecomment-7790887130
[long-g3]: https://github.com/h3m8stle/reel-studio/issues/27#issuecomment-7811847099
[repair]: https://github.com/h3m8stle/reel-studio/issues/97#issuecomment-7811846022
[resume-short]: https://github.com/h3m8stle/reel-studio/issues/26#issuecomment-7670528327
[resume-long]: https://github.com/h3m8stle/reel-studio/issues/27#issuecomment-7806072828
[rehearsal]: https://github.com/h3m8stle/reel-studio/issues/31#issuecomment-7809403121
[28]: https://github.com/h3m8stle/reel-studio/pull/28
[34]: https://github.com/h3m8stle/reel-studio/pull/34
[39]: https://github.com/h3m8stle/reel-studio/pull/39
[40]: https://github.com/h3m8stle/reel-studio/pull/40
[41]: https://github.com/h3m8stle/reel-studio/pull/41
[42]: https://github.com/h3m8stle/reel-studio/pull/42
[43]: https://github.com/h3m8stle/reel-studio/pull/43
[44]: https://github.com/h3m8stle/reel-studio/pull/44
[45]: https://github.com/h3m8stle/reel-studio/pull/45
[52]: https://github.com/h3m8stle/reel-studio/pull/52
[53]: https://github.com/h3m8stle/reel-studio/pull/53
[54]: https://github.com/h3m8stle/reel-studio/pull/54
[58]: https://github.com/h3m8stle/reel-studio/pull/58
[59]: https://github.com/h3m8stle/reel-studio/pull/59
[60]: https://github.com/h3m8stle/reel-studio/pull/60
[62]: https://github.com/h3m8stle/reel-studio/pull/62
[63]: https://github.com/h3m8stle/reel-studio/pull/63
[72]: https://github.com/h3m8stle/reel-studio/pull/72
[76]: https://github.com/h3m8stle/reel-studio/pull/76
[77]: https://github.com/h3m8stle/reel-studio/pull/77
[80]: https://github.com/h3m8stle/reel-studio/pull/80
[86]: https://github.com/h3m8stle/reel-studio/pull/86
[89]: https://github.com/h3m8stle/reel-studio/pull/89
[90]: https://github.com/h3m8stle/reel-studio/pull/90
[91]: https://github.com/h3m8stle/reel-studio/pull/91
[93]: https://github.com/h3m8stle/reel-studio/pull/93
[94]: https://github.com/h3m8stle/reel-studio/pull/94
[95]: https://github.com/h3m8stle/reel-studio/pull/95
[96]: https://github.com/h3m8stle/reel-studio/pull/96
