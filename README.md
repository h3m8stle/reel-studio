# reel-studio

`reel` is a command-line tool for AI video production. You define a pipeline
in a pack; Reel runs its stages, checks the outputs, and pauses for human
approval at review gates.

## Run the demo pipeline

From a fresh clone, you'll need Git, Python 3.12, and [uv](https://docs.astral.sh/uv/).
This text-only demo needs no agent account, paid service, or FFmpeg. Run the
following from the repository root, where `demo-channel` does not yet exist:

```sh
uv sync --python 3.12
uv run reel init --pack demo demo-channel
cp examples/demo-positioning.yaml demo-channel/g1/positioning.yaml
cd demo-channel
uv run reel g1 show
```

G1 is the channel's positioning approval. Replace `REVISION_FROM_SHOW` with
the value after `G1 revision:` in the output, then run these commands from
`demo-channel`:

```sh
uv run reel g1 approve REVISION_FROM_SHOW --by "Demo Owner"
printf 'Make a scene about rain.\n' > idea.md
uv run reel check
uv run reel new rain --pipeline demo.text --brief idea.md
uv run reel tick rain
uv run reel status rain
```

Status should report `write: complete`. Open
`videos/rain/artifacts/write/script.md` inside `demo-channel`: the `write` stage
copies the brief there. Only run packs you trust; pack commands run on your
machine without a sandbox.

## Read more

- [Set up a channel](docs/channels.md): approve positioning, manage pack copies,
  and hand off an approved video.
- [Author a pipeline](docs/pipelines.md): declare command and agent stages,
  checks and media outputs, and recover from failed or stale runs.
- [Review and approve artifacts](docs/gates.md): inspect revisions, record
  feedback, and configure cross-review.
- [Run one stage per item](docs/per-item-stages.md): render scenes independently,
  retry individual items, or upgrade and roll back an existing video.
- [Produce a science Short or Long](docs/science-production.md): install from
  a wheel and run the bundled science pack, including FFmpeg and speech setup.
- [Benchmark a vertical B3 explainer](docs/b3-benchmark.md): choose a reference
  before rendering and record two independent playback reviews.
- [Release notes and acceptance evidence](docs/release-1.0.0.md).
- [Contribute to Reel](CONTRIBUTING.md).
