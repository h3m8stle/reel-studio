from collections.abc import Hashable
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Literal, Self
from unicodedata import normalize

import yaml
from pydantic import BaseModel, ConfigDict, Field
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode, Node

from reel.channel import Name, ReelError, validate_name


class UniqueKeysLoader(yaml.SafeLoader):
    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.checked_mappings: set[MappingNode] = set()

    def construct_object(self, node: Node, deep: bool = False) -> object:
        try:
            return super().construct_object(node, deep)
        except (AttributeError, LookupError, ValueError) as error:
            message = f"Invalid value for YAML tag {node.tag}: {error}"
            raise ConstructorError(None, None, message, node.start_mark) from error

    def flatten_mapping(self, node: MappingNode) -> None:
        if node not in self.checked_mappings:
            # Check each source mapping before inherited keys can enter it.
            self.checked_mappings.add(node)
            merge_key = object()
            seen: set[Hashable] = set()
            entries: list[tuple[Node, Node]] = node.value
            for key_node, _ in entries:
                key: object = (
                    merge_key
                    if key_node.tag == "tag:yaml.org,2002:merge"
                    else self.construct_object(key_node)
                )
                if isinstance(key, Hashable):
                    if key in seen:
                        label = "<<" if key is merge_key else key
                        raise ConstructorError(None, None, f"Duplicate key {label!r}", key_node.start_mark)
                    seen.add(key)
        super().flatten_mapping(node)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Config(StrictModel):
    @classmethod
    def read(cls, path: Path) -> Self:
        return cls.parse(path.read_bytes(), path)

    @classmethod
    def parse(cls, contents: bytes, path: Path) -> Self:
        try:
            # Use the same safe constructors as safe_load while rejecting duplicate keys.
            data: object = yaml.load(contents.decode("utf-8"), Loader=UniqueKeysLoader)
            return cls.model_validate(data)
        except (ValueError, yaml.YAMLError) as error:
            raise ReelError(f"Invalid configuration in {path}: {error}") from error


class ChannelSettings(Config):
    max_retries: int = Field(default=2, ge=0)


class Artifact(StrictModel):
    path: str


class Stage(StrictModel):
    id: Name
    executor: Literal["command"]
    command: list[str] = Field(min_length=1)
    uses: list[str] = Field(default_factory=list)
    needs: list[Name] = Field(default_factory=list)
    produces: dict[Name, Artifact] = Field(min_length=1)


class Pipeline(StrictModel):
    stages: list[Stage] = Field(min_length=1)

    def ordered_stages(self, pack_dir: Path) -> tuple[Stage, ...]:
        stages: dict[str, Stage] = {}
        producers: dict[str, str] = {}
        for stage in self.stages:
            if stage.id in stages:
                raise ReelError(f"Duplicate stage {stage.id!r}.")
            stages[stage.id] = stage
            if not stage.command[0] or any("\x00" in argument for argument in stage.command):
                raise ReelError(f"Stage {stage.id!r} has an invalid command.")
            for name in stage.uses:
                used_file = pack_dir / relative_path(name)
                if not used_file.is_file() or not used_file.resolve().is_relative_to(pack_dir.resolve()):
                    raise ReelError(f"Stage {stage.id!r} uses missing or invalid file {name!r}.")

            output_paths: list[Path] = []
            for name, artifact in stage.produces.items():
                if name == "brief" or name in producers:
                    raise ReelError(f"Stage {stage.id!r} defines a duplicate or reserved artifact {name!r}.")
                producers[name] = stage.id
                path = relative_path(artifact.path)
                # Default macOS volumes can alias both case and Unicode forms of a name.
                normalized = Path(normalize("NFD", str(path).casefold()))
                if any(
                    normalized.is_relative_to(other) or other.is_relative_to(normalized)
                    for other in output_paths
                ):
                    raise ReelError(f"Stage {stage.id!r} has overlapping artifact paths: {path}")
                output_paths.append(normalized)

        sorter: TopologicalSorter[str] = TopologicalSorter()
        for stage in self.stages:
            dependencies = []
            for name in stage.needs:
                if name == "brief":
                    continue
                if name not in producers:
                    raise ReelError(f"Stage {stage.id!r} needs unknown artifact {name!r}.")
                dependencies.append(producers[name])
            sorter.add(stage.id, *dependencies)
        try:
            return tuple(stages[name] for name in sorter.static_order())
        except CycleError as error:
            raise ReelError(f"Stage graph contains a cycle: {' -> '.join(error.args[1])}") from error


class Pack(Config):
    pipelines: dict[Name, Pipeline] = Field(min_length=1)


@dataclass(frozen=True)
class ResolvedPipeline:
    pack_dir: Path
    stages: tuple[Stage, ...]


def relative_path(value: str) -> Path:
    path = Path(value)
    invalid_character = any(char in value for char in "\x00\r\n")
    if path.is_absolute() or not path.parts or ".." in path.parts or invalid_character:
        raise ReelError(f"Expected a relative path inside its directory, got {value!r}.")
    return path


def load_pack(pack_dir: Path) -> Pack:
    manifest = pack_dir / "pack.yaml"
    if not manifest.is_file():
        raise ReelError(f"Pack manifest is missing: {manifest}")
    return Pack.read(manifest)


def resolve_pipeline(pack_dir: Path, name: str, pipeline: Pipeline) -> ResolvedPipeline:
    try:
        return ResolvedPipeline(pack_dir=pack_dir, stages=pipeline.ordered_stages(pack_dir))
    except ReelError as error:
        raise ReelError(f"Pipeline {pack_dir.name}.{name}: {error}") from error


def load_pipeline(root: Path, qualified_name: str) -> ResolvedPipeline:
    pack, separator, name = qualified_name.partition(".")
    if not separator:
        raise ReelError(f"Use a pack-prefixed pipeline name such as demo.text; got {qualified_name!r}.")
    validate_name(pack, "pack")
    validate_name(name, "pipeline")
    pack_dir = root / "packs" / pack
    pipeline = load_pack(pack_dir).pipelines.get(name)
    if pipeline is None:
        raise ReelError(f"Unknown pipeline {qualified_name!r}.")
    return resolve_pipeline(pack_dir, name, pipeline)


def check_channel(root: Path) -> None:
    ChannelSettings.read(root / "channel.yaml")
    try:
        pack_dirs = sorted(
            path for path in (root / "packs").iterdir() if path.is_dir() and not path.name.startswith(".")
        )
    except FileNotFoundError:
        pack_dirs = []
    if not pack_dirs:
        raise ReelError("The channel has no packs.")
    for pack_dir in pack_dirs:
        validate_name(pack_dir.name, "pack")
        for name, pipeline in load_pack(pack_dir).pipelines.items():
            resolve_pipeline(pack_dir, name, pipeline)
