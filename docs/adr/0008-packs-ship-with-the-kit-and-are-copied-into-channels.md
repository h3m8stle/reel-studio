# Packs ship with the kit and are copied into each channel

Packs are part of the kit. `reel init` and `reel pack add` copy a pack into the
channel, and `reel pack update` brings in a newer kit version, showing the diff and
warning when the channel has changed its copy. Each channel is its own git repository
holding its identity, its harness settings and its packs, so a video's history is tied
to the exact pack it was made with, and a channel adapts a pack by editing its copy.
Heavy pack dependencies (`node_modules`, voice models, browsers) are not copied; they
live in one shared cache per dependency version.

## Considered Options

- Packs in a shared folder next to the channels, referenced by each channel: one copy
  to fix, but a channel repository could not tell which pack version made a video.
- A machine-wide channel registry, as in the previous harness
  (`~/.reel/channels.json`): unnecessary once each channel is self-contained.
