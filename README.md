# reel-studio

`reel` is a command-line shell that orchestrates AI video production.
A channel declares *what* to make (artifacts, stages, checks, gates); `reel`
runs the stages, checks every artifact, keeps spend in budget and
stops at human gates. The core never knows what a video is about.

> Status: early development. See the open issues and pull requests for progress.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- `git`; `ffmpeg`/`ffprobe` for media checks

## Development

```bash
uv sync
uv run pre-commit install
uv run pytest
uv run reel --version
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch, commit and pull request rules.
