# reel-studio

`reel` is a macOS command-line shell that orchestrates AI video production.
A channel declares *what* to make (artifacts, stages, checks, gates); `reel`
runs the stages in a sandbox, checks every artifact, keeps spend in budget and
stops at human gates. The core never knows what a video is about.

> Status: the code is being moved in module by module. See the open issues and
> pull requests for progress.

## Requirements

- macOS (the sandbox uses `sandbox-exec`)
- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- `git`; `ffmpeg`/`ffprobe` for media checks

## Development

```bash
uv sync
uv run pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch, commit and pull request rules.
