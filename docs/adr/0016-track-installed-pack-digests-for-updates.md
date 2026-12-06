# Track installed pack digests for updates

[ADR-0008](0008-packs-ship-with-the-kit-and-are-copied-into-channels.md) copies
each pack from the kit into `packs/<pack>/`, and
[ADR-0011](0011-stale-follows-the-stage-fingerprint.md) restricts a pack folder
digest to detecting local edits during `reel pack update`, never stage staleness.
Store each installed pack's baseline digest in `packs/.installed/<pack>` as a
64-character lowercase SHA-256 hex digest and a newline, committed with the
channel repository. Keeping this marker outside `channel.yaml` preserves editor
comments and concurrent settings saves, and keeping a dot-directory under
`packs/` leaves `packs/<pack>/` identical to the kit copy and invisible to
`reel check` pack discovery.

Compute the canonical pack digest as the SHA-256 hex digest of a UTF-8 JSON
array sorted by POSIX relative path: `["f", path, sha256]` for regular files and
`["x", path, sha256]` when the owner execute bit (`0o100`) is set. Reject
symbolic links and special files in kit packs; when scanning a channel's copy,
record them via `lstat` (`["l", path, link_target]` or `["s", path, file_type]`)
without following links so external files are never read and `--force` can still
replace them. Ignore empty directories (which Git does not track) and runtime
artifacts (`__pycache__/`, `*.pyc`, `.DS_Store`) across copy, digest, and diff.

`reel pack update <pack>` compares `(installed, channel, kit)` digests and shows
a unified diff from `packs/<pack>` to `kit/<pack>`:

- When `channel == kit`, the pack is up to date (recording the baseline if the
  marker was missing or behind).
- When `installed == kit` and `channel != kit`, the kit has not changed, so the
  command keeps local edits (`exit 0`) unless `--force` explicitly restores the
  kit copy.
- When `installed != kit` and `channel == installed`, the command prints the
  unified diff, replaces `packs/<pack>/` through a `packs/.swap-<pack>/`
  recovery journal while holding exclusive `tick.lock` locks on videos using the
  pack, and updates `packs/.installed/<pack>`.
- When `channel != kit` and `channel != installed` (including a missing marker),
  the command prints the unified diff, warns that local edits would be lost, and
  exits non-zero without touching disk unless `--force` is passed.

## Considered Options

- Keep a hidden `.base/<pack>/` copy for automatic three-way merges: duplicates
  every pack in git and risks half-merged prompts or `pack.yaml` graphs, whereas
  the channel's own git history already supports `git diff` and `git checkout -p`.
- Copy updated files onto `packs/<pack>/` (`dirs_exist_ok=True`) instead of
  replacing the directory tree: leaves removed kit files or extra local files
  behind so the updated folder no longer matches the kit digest.
