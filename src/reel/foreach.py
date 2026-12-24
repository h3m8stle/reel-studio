from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps, loads
from pathlib import Path

import yaml
from pydantic import JsonValue, TypeAdapter

from reel.artifacts import ArtifactHashes, artifact_hashes, missing_artifacts
from reel.channel import Name, ReelError
from reel.fingerprint import digest_payload
from reel.pipeline import Foreach, StrictModel, load_items_yaml


class Item(StrictModel):
    id: Name
    data: dict[str, JsonValue]


items_adapter = TypeAdapter(list[Item])

# A foreach source is written by a stage, possibly an agent, so its size is
# bounded before it is parsed. A scene list needs a few hundred bytes per scene
# and a Long has tens of scenes; these caps leave ample room for that while
# keeping parsing, state and a tick's per-item work small.
MAX_SOURCE_BYTES = 1024 * 1024
MAX_ITEMS = 1000


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key {key!r}.")
        result[key] = value
    return result


def read_items(
    video: Path, source: Path, foreach: Foreach, *, approved_digest: str | None = None
) -> tuple[Item, ...]:
    try:
        if missing_artifacts(video, (source.relative_to(video),)) or not source.is_file():
            raise ReelError("Expected an existing text file.")
        with source.open("rb") as stream:
            contents = stream.read(MAX_SOURCE_BYTES + 1)
        if len(contents) > MAX_SOURCE_BYTES:
            raise ReelError(f"The file is larger than {MAX_SOURCE_BYTES} bytes.")
        if approved_digest is not None and sha256(contents).hexdigest() != approved_digest:
            raise ReelError("The render list no longer matches the approved storyboard.")
        data: object
        if foreach.format == "json":
            data = loads(contents.decode("utf-8"), object_pairs_hook=unique_object)
        else:
            data = load_items_yaml(contents.decode("utf-8"))
        if isinstance(data, list) and len(data) > MAX_ITEMS:
            raise ReelError(f"The list has more than {MAX_ITEMS} items.")
        items = items_adapter.validate_python(data, strict=True)
        if len({item.id for item in items}) != len(items):
            raise ReelError("Item IDs must be unique.")
        dumps([item.model_dump() for item in items], allow_nan=False)
        return tuple(items)
    except (ReelError, ValueError, OSError, yaml.YAMLError, RecursionError) as error:
        raise ReelError(f"Invalid foreach source {foreach.artifact!r} ({source.name}): {error}") from error


@dataclass(frozen=True)
class Member:
    id: str
    path: Path
    hashes: ArtifactHashes


@dataclass(frozen=True)
class Collection:
    stage: str
    source: Path
    foreach: Foreach
    name: str
    members: tuple[Member, ...]
    source_items: tuple[Item, ...]

    @property
    def fingerprint_data(self) -> list[list[str]]:
        return [[member.id, member.hashes.kind, member.hashes.official] for member in self.members]

    def write(self, path: Path) -> None:
        value = {
            "schema_version": 1,
            "items": [{"id": member.id, "path": str(member.path)} for member in self.members],
        }
        path.write_text(dumps(value), encoding="utf-8")

    def recheck(self, video: Path, *, check_source: bool) -> None:
        if check_source:
            latest = read_items(video, self.source, self.foreach)
            if digest_payload([item.model_dump() for item in latest]) != digest_payload(
                [item.model_dump() for item in self.source_items]
            ):
                raise ReelError(f"Collection {self.name!r} changed during the stage: foreach source changed.")
        for member in self.members:
            label = f"{self.stage}[{member.id}].{self.name}"
            try:
                current = member_hashes(video, member)
            except (ReelError, OSError) as error:
                raise ReelError(f"{label}: {error}") from error
            if current != member:
                raise ReelError(f"{label}: collection artifact changed during the stage.")


def member_hashes(video: Path, member: Member) -> Member:
    if missing_artifacts(video, (member.path.relative_to(video),)):
        raise ReelError("Artifact is missing.")
    return replace(member, hashes=artifact_hashes(member.path))
