# reel-studio

`reel` is a command-line shell that orchestrates AI video production.
A channel declares *what* to make (artifacts, stages, checks, gates); `reel`
runs the stages, checks every artifact, keeps spend in budget and
stops at human gates. The core never knows what a video is about.

> Status: early development. See the open issues and pull requests for progress.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- `git`; `ffmpeg`/`ffprobe` for media checks

## Run the demo pipeline

Run these commands from a directory where `demo-channel` can be created.

```bash
reel init --pack demo demo-channel
cd demo-channel
printf 'Make a scene about rain.\n' > idea.md
reel check
reel new rain --pipeline demo.text --brief idea.md
reel tick rain
reel status rain
```

The `write` stage copies the brief to `videos/rain/artifacts/write/script.md`.
The channel keeps its identity in `channel.md`, its harness settings in
`channel.yaml` and its editable copy of the demo pack in `packs/demo/`.

Each pack declares named pipelines in `pack.yaml`. The CLI qualifies a pipeline
name with its pack, as in `demo.text`. A `command` stage declares its argument list,
any pack files it `uses`, the named artifacts it `needs` and the artifacts it
`produces`. The harness runs the command in the pack directory. It provides the
brief path in `REEL_BRIEF`, a JSON object mapping declared inputs to absolute paths
in `REEL_INPUTS` and a staging directory in `REEL_STAGING`. The stage writes its
declared output paths relative to staging. After a successful command with every
declared artifact present, the harness promotes the artifact set as one directory.

A failed stage stops the current tick. Run `reel tick` again to retry it up to
`max_retries` times, which defaults to two retries after the first attempt.
After an interruption, tick restarts the interrupted stage and keeps completed
stages. If the interrupted tick's command is still running, wait for it to exit
before retrying. Each video records its progress in `state.json`.

## Development

```bash
uv sync
uv run pre-commit install
uv run pytest
uv run reel --version
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch, commit and pull request rules.
