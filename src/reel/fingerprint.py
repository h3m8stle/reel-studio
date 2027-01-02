import os
import subprocess
from collections.abc import Mapping
from hashlib import file_digest, sha256
from json import dumps
from pathlib import Path

from reel.artifacts import artifact_hashes
from reel.channel import ReelError, StagePrerequisiteError
from reel.pipeline import AgentStage, CommandStage, ResolvedDependency, Stage, VideoParam
from reel.stage_environment import IN_STAGE_ENV


def stage_params(stage: Stage, params: dict[str, VideoParam]) -> dict[str, VideoParam]:
    missing = set(stage.params)
    missing.difference_update(params, stage.param_defaults)
    if missing:
        raise ReelError(f"Stage {stage.id!r} is missing video parameters: {', '.join(sorted(missing))}.")
    return {name: params[name] if name in params else stage.param_defaults[name] for name in stage.params}


def digest_payload(payload: object) -> str:
    return sha256(dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _runtime_identity(pack_dir: Path, probe: Path, brief: Path | None) -> bytes:
    env = {**os.environ, IN_STAGE_ENV: "1", "REEL_BRIEF": str(brief) if brief else ""}
    env.pop("NODE_OPTIONS", None)
    try:
        result = subprocess.run(
            ["python3", "-I", "-B", "--", str(probe)],
            cwd=pack_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=True,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise StagePrerequisiteError(
            f"Cannot determine runtime for {pack_dir.name!r}. Check the pack's runtime requirements."
        ) from error
    return result.stdout


def stage_fingerprint(
    stage: Stage,
    inputs: dict[str, Path],
    params: dict[str, VideoParam],
    used_files: dict[str, Path],
    prompt: str,
    pack_dependencies: Mapping[str, ResolvedDependency],
    *,
    pack_dir: Path,
    recorded_files: Mapping[str, str] | None = None,
) -> tuple[str, bytes | None]:
    """Return the fingerprint and the exact installed probe output it binds."""
    brief = inputs.get("brief")
    # The installed probe may open the brief; never pass it a special file.
    if brief is not None and not brief.is_file():
        raise ReelError(f"Brief must be a regular file: {brief.name}")
    dependencies = {}
    for name, path in used_files.items():
        if isinstance(stage, AgentStage) and name == stage.prompt:
            continue
        with path.open("rb") as stream:
            dependencies[name] = file_digest(stream, "sha256").hexdigest()
    if isinstance(stage, AgentStage):
        dependencies[stage.prompt] = sha256(prompt.encode("utf-8")).hexdigest()
    runtime = None
    # Only run an installed probe, never channel code, during status or gate inspection.
    if isinstance(stage, CommandStage):
        # Pack-prefixed probes avoid module collisions between standalone Python packs.
        for name in ("runtime_identity.py", f"{pack_dir.name.replace('-', '_')}_runtime_identity.py"):
            if name not in used_files:
                continue
            probe = Path(__file__).parent / "packs" / pack_dir.name / name
            if probe.is_file():
                runtime = _runtime_identity(pack_dir, probe, brief)
                dependencies[name] = digest_payload([dependencies[name], sha256(runtime).hexdigest()])
                break

    # Distinguish an artifact directory from a file containing its hash inventory.
    artifacts = {}
    for name, path in inputs.items():
        if recorded_files is not None and name in recorded_files:
            # Reconstruct a historical text review after an in-place draft edit.
            artifacts[name] = ["file", recorded_files[name]]
            continue
        hashes = artifact_hashes(path)
        artifacts[name] = [hashes.kind, hashes.official]
    # Hash the resolved params below, not the defaults an explicit value can bypass.
    declaration = stage.model_dump(mode="json", exclude={"param_defaults"})
    # Keep legacy fingerprints when optional artifact flags are off.
    for output in declaration["produces"].values():
        if not output["media"]:
            del output["media"]
        if not output["diagnostic"]:
            del output["diagnostic"]
    # Naming a reviewer does not change what a stage makes (ADR-0017), and stages
    # without a rubric keep the fingerprints they had before review stages existed.
    declaration.pop("review", None)
    if isinstance(stage, AgentStage):
        if stage.rubric is None:
            del declaration["rubric"]
        elif not stage.rubric.targets:
            del declaration["rubric"]["targets"]
    if stage.foreach is None:
        del declaration["foreach"]
    if not stage.needs_collections:
        del declaration["needs_collections"]
    if not stage.dependencies:
        del declaration["dependencies"]
    else:
        declaration["dependencies"] = {
            name: list(pack_dependencies[name].resolve_identity()) for name in stage.dependencies
        }
    return digest_payload([1, declaration, dependencies, artifacts, params]), runtime
