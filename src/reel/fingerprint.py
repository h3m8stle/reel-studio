from hashlib import file_digest, sha256
from json import dumps
from pathlib import Path

from pydantic import FiniteFloat

from reel.artifacts import artifact_hashes
from reel.channel import ReelError
from reel.pipeline import Stage, resolve_used_file

type VideoParam = str | bool | int | FiniteFloat | None


def stage_params(stage: Stage, params: dict[str, VideoParam]) -> dict[str, VideoParam]:
    missing = sorted(set(stage.params) - params.keys())
    if missing:
        raise ReelError(f"Stage {stage.id!r} is missing video parameters: {', '.join(missing)}.")
    return {name: params[name] for name in stage.params}


def stage_fingerprint(
    pack_dir: Path, stage: Stage, inputs: dict[str, Path], params: dict[str, VideoParam]
) -> str:
    dependencies = {}
    for name in stage.uses:
        with resolve_used_file(pack_dir, f"Stage {stage.id!r}", name).open("rb") as stream:
            dependencies[name] = file_digest(stream, "sha256").hexdigest()

    # Distinguish an artifact directory from a file containing its hash inventory.
    artifacts = {}
    for name, path in inputs.items():
        hashes = artifact_hashes(path)
        artifacts[name] = [hashes.kind, hashes.official]
    # A legacy artifact had no media field. Keep the fingerprints of text stages.
    text_fields = {name: {"media"} for name, artifact in stage.produces.items() if not artifact.media}
    declaration = stage.model_dump(mode="json", exclude={"produces": text_fields})
    payload = [1, declaration, dependencies, artifacts, params]
    return sha256(dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
