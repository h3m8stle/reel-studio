from __future__ import annotations

from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from graphlib import CycleError, TopologicalSorter
from hashlib import file_digest, sha256
from json import dumps
from os import close, fdopen, fstat
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Annotated, Literal, Self
from unicodedata import category, normalize

import yaml
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, model_validator
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode, Node

from reel._dependency_setup import executable_error
from reel.channel import Name, ReelError, StagePrerequisiteError, channel_path, validate_name

if TYPE_CHECKING:
    from reel.playback import PlaybackPlan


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


class ItemsLoader(UniqueKeysLoader):
    """Safe YAML without anchors or aliases, so a small file cannot expand into a huge one."""

    def fetch_anchor(self) -> None:
        raise yaml.YAMLError("YAML anchors and aliases are not allowed.")

    def fetch_alias(self) -> None:
        raise yaml.YAMLError("YAML anchors and aliases are not allowed.")


def load_items_yaml(contents: str) -> object:
    return yaml.load(contents, Loader=ItemsLoader)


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
            data = yaml.load(contents.decode("utf-8"), Loader=UniqueKeysLoader)
            return cls.model_validate(data)
        except (ValueError, yaml.YAMLError) as error:
            raise ReelError(f"Invalid configuration in {path}: {error}") from error


class FormatCheck(StrictModel):
    kind: Literal["format"]
    format: Literal["mp4", "wav"]


class AspectRatioCheck(StrictModel):
    kind: Literal["aspect_ratio"]
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class DurationCheck(StrictModel):
    kind: Literal["duration"]
    min_seconds: FiniteFloat | None = Field(default=None, ge=0)
    max_seconds: FiniteFloat | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        if self.min_seconds is None and self.max_seconds is None:
            raise ValueError("Duration requires at least one bound.")
        if self.min_seconds is not None and self.max_seconds is not None:
            if self.min_seconds > self.max_seconds:
                raise ValueError("Duration minimum exceeds maximum.")
        return self


class AudioPresentCheck(StrictModel):
    kind: Literal["audio_present"]


type MediaCheck = Annotated[
    FormatCheck | AspectRatioCheck | DurationCheck | AudioPresentCheck,
    Field(discriminator="kind"),
]


type DependencyVersion = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")]


class PackDependency(StrictModel):
    version: DependencyVersion
    command: list[str] = Field(min_length=1)
    uses: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class ResolvedDependency:
    name: str
    version: str
    command: tuple[str, ...]
    uses: tuple[str, ...]
    pack_dir: Path

    _digest: str | None = field(default=None, init=False, repr=False, compare=False)

    def read_setup_digest(self) -> str:
        # One successful snapshot per declaration load, shared by hashing and execution.
        if self._digest is not None:
            return self._digest
        if not self.command[0] or any("\x00" in argument for argument in self.command):
            raise ReelError(f"Dependency {self.name!r} has an invalid command.")
        digest = dependency_digest(self.pack_dir, self.name, self.version, self.command, self.uses)
        program = Path(self.command[0])
        if program.is_absolute():
            self.validate_executable(program)
        object.__setattr__(self, "_digest", digest)
        return digest

    def validate_executable(self, program: Path) -> None:
        try:
            message = executable_error(program, self.pack_dir, self.uses)
        except OSError as error:
            raise StagePrerequisiteError(
                f"Dependency {self.name!r}: Cannot inspect executable {program}: {error}"
            ) from error
        if message:
            raise ReelError(f"Dependency {self.name!r}: {message}")

    def resolve_identity(self) -> tuple[str, str]:
        return (self.version, self.read_setup_digest())


class CommandCheck(StrictModel):
    artifact: Name
    command: list[str] = Field(min_length=1)
    uses: list[str] = Field(default_factory=list)
    dependencies: list[Name] = Field(default_factory=list)
    blocking: bool = True


class BuiltinCheck(StrictModel):
    artifact: Name
    builtin: MediaCheck
    blocking: bool = True


type Check = CommandCheck | BuiltinCheck


class ChannelSettings(Config):
    checks: dict[Name, Check] = Field(default_factory=dict)
    max_retries: int = Field(default=2, ge=0)

    @model_validator(mode="after")
    def reject_pack_dependencies(self) -> Self:
        for name, check in self.checks.items():
            if "dependencies" in check.model_fields_set:
                raise ValueError(f"Channel check {name!r} cannot declare dependencies.")
        return self


class Artifact(StrictModel):
    path: str
    media: bool = False
    diagnostic: bool = False


class Foreach(StrictModel):
    artifact: Name
    format: Literal["yaml", "json"]


type VideoParam = str | bool | int | FiniteFloat | None


class StageDefinition(StrictModel):
    id: Name
    gate: Name | None = None
    # The review stage that must clear this stage's output before its gate opens (ADR-0017).
    review: Name | Annotated[list[Name], Field(min_length=2)] | None = None
    uses: list[str] = Field(default_factory=list)
    dependencies: list[Name] = Field(default_factory=list)
    needs: list[Name] = Field(default_factory=list)
    needs_collections: list[Name] = Field(default_factory=list)
    foreach: Foreach | None = None
    params: list[Name] = Field(default_factory=list)
    param_defaults: dict[Name, VideoParam] = Field(default_factory=dict)
    produces: dict[Name, Artifact] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_param_defaults(self) -> Self:
        if self.param_defaults and (unknown := self.param_defaults.keys() - self.params):
            names = ", ".join(sorted(unknown))
            raise ValueError(f"Stage {self.id!r} has defaults not declared in params: {names}.")
        return self

    @property
    def review_chain(self) -> tuple[str, ...]:
        if isinstance(self.review, list):
            return tuple(self.review)
        return (self.review,) if self.review is not None else ()

    @property
    def reviewer(self) -> str | None:
        return self.review_chain[-1] if self.review_chain else None

    @property
    def produces_media(self) -> bool:
        return all(artifact.media for artifact in self.produces.values())

    @property
    def has_diagnostics(self) -> bool:
        return any(artifact.diagnostic for artifact in self.produces.values())


class CommandStage(StageDefinition):
    executor: Literal["command"]
    command: list[str] = Field(min_length=1)


class ReviewRubric(StrictModel):
    """The pack files a review stage judges by; both must be listed in its `uses`."""

    criteria: str
    severities: str
    targets: list[Name] = Field(default_factory=list)


type Severity = Literal["blocker", "major", "minor"]


class RubricSeverities(Config):
    # The rubric fixes the severity of every defect code (ADR-0017).
    severities: dict[Name, Severity] = Field(min_length=1)
    # Rubric items the reviewer must judge; one it cannot judge goes to the owner.
    required: list[Name] = Field(default_factory=list)


class AgentStage(StageDefinition):
    executor: Literal["agent"]
    agent: Literal["codex", "claude", "agy", "omp"]
    model: str
    prompt: str
    # Set only on a review stage, which another stage names with `review:`.
    rubric: ReviewRubric | None = None


type Stage = Annotated[CommandStage | AgentStage, Field(discriminator="executor")]

BLOCKED_FILENAME = "BLOCKED.md"
REVIEW_FILENAME = "review.json"


def is_review_stage(stage: Stage) -> bool:
    return isinstance(stage, AgentStage) and stage.rubric is not None


def is_log_or_blocker(name: str, artifact: Artifact) -> bool:
    """Whether an artifact looks like a stage log or blocker, which a reviewer must not read."""
    parts = [normalize("NFD", part.casefold()) for part in Path(artifact.path).parts]
    return (
        name == "log"
        or name.endswith(("-log", "_log"))
        or any(part == BLOCKED_FILENAME.casefold() or part.endswith(".log") for part in parts)
    )


def validate_rubric(pack_dir: Path, stage: AgentStage, rubric: ReviewRubric) -> None:
    for name in (rubric.criteria, rubric.severities):
        if name not in stage.uses:
            raise ReelError(f"Review stage {stage.id!r} must list its rubric file {name!r} in uses.")
    criteria = resolve_used_file(pack_dir, f"Review stage {stage.id!r}", rubric.criteria)
    try:
        criteria.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise ReelError(f"Review stage {stage.id!r} rubric {rubric.criteria!r} must be UTF-8.") from error
    severities = resolve_used_file(pack_dir, f"Review stage {stage.id!r}", rubric.severities)
    try:
        RubricSeverities.read(severities)
    except ReelError as error:
        raise ReelError(
            f"Review stage {stage.id!r} has no severities table in {rubric.severities!r}: {error}"
        ) from error


def reject_foreach_reviews(stages: Iterable[Stage]) -> None:
    """Refuse cross-review around foreach: a review judges single artifacts, not items or collections."""
    for stage in stages:
        if (stage.review is not None or is_review_stage(stage)) and (
            stage.foreach or (stage.needs_collections and not isinstance(stage.review, list))
        ):
            role = "Review stage" if is_review_stage(stage) else "Reviewed stage"
            raise ReelError(f"{role} {stage.id!r} cannot use foreach or needs_collections.")


def storyboard_draw_stage(stage: Stage, stages: Iterable[Stage]) -> AgentStage | None:
    """A storyboard collects one ungated drawing stage and may reopen for its repairs."""
    if (
        stage.gate != "storyboard"
        or not isinstance(stage, CommandStage)
        or stage.foreach is not None
        or stage.review is not None
        or len(stage.needs_collections) != 1
    ):
        return None
    drawing = stage.needs_collections[0]
    return next(
        (
            candidate
            for candidate in stages
            if isinstance(candidate, AgentStage)
            and candidate.foreach is not None
            and candidate.gate is None
            and drawing in candidate.produces
        ),
        None,
    )


def stage_dependencies(stage: Stage, producers: dict[str, str]) -> set[str]:
    names = [*stage.needs, *stage.needs_collections]
    if stage.foreach:
        names.append(stage.foreach.artifact)
    return {producers[name] for name in names if name in producers}


def ancestors(stage: str, dependencies: dict[str, set[str]]) -> set[str]:
    seen = {stage}
    pending = [stage]
    while pending:
        for parent in dependencies[pending.pop()] - seen:
            seen.add(parent)
            pending.append(parent)
    return seen


def validate_reviews(
    stages: dict[str, Stage], producers: dict[str, str], order: list[str]
) -> dict[str, tuple[str, ...]]:
    """Validate review participants and the inputs available before each gate."""
    reviews: dict[str, tuple[str, ...]] = {}
    participants: set[str] = set()
    dependencies = {stage.id: stage_dependencies(stage, producers) for stage in stages.values()}
    for stage in stages.values():
        if not stage.review_chain:
            continue
        chain = stage.review_chain
        if stage.gate is None:
            raise ReelError(f"Stage {stage.id!r} declares review {stage.review!r} but has no gate.")
        if unknown := set(chain) - stages.keys():
            raise ReelError(f"Stage {stage.id!r} declares unknown review stage {sorted(unknown)[0]!r}.")
        reviewer = stages[chain[-1]]
        if not isinstance(reviewer, AgentStage) or reviewer.rubric is None:
            raise ReelError(f"Review stage {reviewer.id!r} has no rubric.")
        if (
            stage.id in chain
            or is_review_stage(stage)
            or participants.intersection(chain)
            or len(set(chain)) != len(chain)
        ):
            raise ReelError(f"Review stage {reviewer.id!r} must review exactly one other stage.")
        if reviewer.gate is not None or reviewer.review is not None:
            raise ReelError(f"Review stage {reviewer.id!r} cannot have its own gate or review.")
        if reviewer.dependencies:
            raise ReelError(f"Review stage {reviewer.id!r} cannot use pack dependencies.")
        if [artifact.path for artifact in reviewer.produces.values()] != [REVIEW_FILENAME]:
            raise ReelError(
                f"Review stage {reviewer.id!r} must produce exactly one artifact at {REVIEW_FILENAME}."
            )
        if isinstance(stage, AgentStage) and (stage.agent, stage.model) == (reviewer.agent, reviewer.model):
            raise ReelError(
                f"Review stage {reviewer.id!r} must use a different agent or model than stage {stage.id!r}."
            )
        available = ancestors(stage.id, dependencies)
        sources = dependencies[reviewer.id]
        if len(chain) == 1:
            if any(
                stages[producers[name]].produces[name].media for name in reviewer.needs if name != "brief"
            ):
                raise ReelError(f"Text review stage {reviewer.id!r} cannot use media artifacts.")
            if stage.id not in sources:
                raise ReelError(f"Review stage {reviewer.id!r} must read an artifact of stage {stage.id!r}.")
            if not sources <= available:
                raise ReelError(
                    f"Review stage {reviewer.id!r} can read only artifacts of stage {stage.id!r} "
                    "and of the stages it depends on."
                )
            if reviewer.rubric.targets:
                raise ReelError(f"Text review {reviewer.id!r} cannot declare video repair targets.")
        else:
            validate_video_review(stage, reviewer, chain, stages, producers, dependencies, order)
        reviews[stage.id] = chain
        participants.update(chain)

    for stage in stages.values():
        if isinstance(stage, AgentStage) and stage.agent == "omp":
            if stage.rubric is None:
                raise ReelError("OMP is available only for text review.")
            provider, _, model = stage.model.partition("/")
            if provider != "openai-codex" or not model.strip():
                raise ReelError("OMP review requires an openai-codex/<model> subscription model.")
        if is_review_stage(stage) and stage.id not in participants:
            raise ReelError(f"Review stage {stage.id!r} is not named by any stage's review.")
    return reviews


def validate_video_review(
    maker: Stage,
    reviewer: AgentStage,
    chain: tuple[str, ...],
    stages: dict[str, Stage],
    producers: dict[str, str],
    dependencies: dict[str, set[str]],
    order: list[str],
) -> None:
    from reel.agents import AGENT_ADAPTERS

    if not maker.produces_media or len(maker.produces) != 1:
        raise ReelError(f"Video review maker {maker.id!r} must produce one final media artifact.")
    eligible = ancestors(maker.id, dependencies)
    available = eligible.copy()
    extractors = set(chain[:-1])
    for name in chain[:-1]:
        step = stages[name]
        if not isinstance(step, CommandStage) or step.gate or step.review or step.foreach:
            raise ReelError(f"Review extraction stage {name!r} must be a command without a gate or foreach.")
        if not dependencies[name] <= available:
            raise ReelError(f"Review extraction stage {name!r} has inputs unavailable before {maker.id!r}.")
        available = available | {name}
    sources = dependencies[reviewer.id]
    if len(reviewer.needs) != 1 or not sources or not sources <= extractors or "brief" in reviewer.needs:
        raise ReelError(f"Video reviewer {reviewer.id!r} must need only extracted evidence.")
    evidence_name = reviewer.needs[0]
    evidence_producer = producers[evidence_name]
    if maker.id not in ancestors(evidence_producer, dependencies):
        raise ReelError(f"Video review extraction must read the final made by {maker.id!r}.")
    if not stages[evidence_producer].produces[evidence_name].media:
        raise ReelError(f"Video reviewer {reviewer.id!r} must need media evidence.")
    if not getattr(AGENT_ADAPTERS.get(reviewer.agent), "reads_images", False):
        raise ReelError(f"Review stage {reviewer.id!r} adapter {reviewer.agent!r} cannot read images.")
    for name, inputs in dependencies.items():
        if name not in chain and extractors.intersection(inputs):
            raise ReelError(f"Stage {name!r} cannot consume review extraction artifacts.")
    targets = reviewer.rubric.targets if reviewer.rubric else []
    if not targets or len(targets) != len(set(targets)):
        raise ReelError(f"Video reviewer {reviewer.id!r} must declare distinct repair targets.")
    # A storyboard can reopen for its collected drawing only. All other gates
    # still exclude every target feeding them.
    for name in order[: order.index(maker.id)]:
        prior = stages[name]
        if prior.gate:
            protected = ancestors(name, dependencies)
            drawing = storyboard_draw_stage(prior, stages.values())
            if drawing is not None:
                protected.discard(drawing.id)
            eligible -= protected
    for target in targets:
        if target not in eligible:
            raise ReelError(f"Video reviewer {reviewer.id!r} has invalid repair target {target!r}.")


class Pipeline(StrictModel):
    stages: list[Stage] = Field(min_length=1)

    def resolve(
        self,
        pack_dir: Path,
        pack_dependencies: Mapping[str, ResolvedDependency] | None = None,
    ) -> ResolvedPipeline:
        from reel.playback import PLAYBACK_DECLARATION, read_playback_plan

        available_dependencies = {} if pack_dependencies is None else dict(pack_dependencies)
        playback = None
        stages: dict[str, Stage] = {}
        agent_prompts: dict[str, str] = {}
        producers: dict[str, str] = {}
        gates: set[str] = set()
        for stage in self.stages:
            if stage.id in stages:
                raise ReelError(f"Duplicate stage {stage.id!r}.")
            stages[stage.id] = stage
            if stage.gate is not None:
                if stage.gate in gates:
                    raise ReelError(f"Duplicate gate {stage.gate!r}.")
                gates.add(stage.gate)
            if isinstance(stage, AgentStage):
                if not stage.model or any(char.isspace() or category(char) == "Cc" for char in stage.model):
                    raise ReelError(f"Stage {stage.id!r} has an invalid model.")
                agent_prompts[stage.id] = read_agent_prompt(pack_dir, stage)
                if stage.rubric is not None:
                    validate_rubric(pack_dir, stage, stage.rubric)
            elif not stage.command[0] or any("\x00" in argument for argument in stage.command):
                raise ReelError(f"Stage {stage.id!r} has an invalid command.")
            for name in stage.uses:
                used = resolve_used_file(pack_dir, f"Stage {stage.id!r}", name)
                if stage.gate == "g3" and name == PLAYBACK_DECLARATION:
                    playback = read_playback_plan(used, stage)
            select_dependencies(f"Stage {stage.id!r}", stage.dependencies, available_dependencies)

            if any(artifact.media for artifact in stage.produces.values()):
                if isinstance(stage, AgentStage):
                    raise ReelError(f"Agent stage {stage.id!r} cannot produce media artifacts.")
                # A storyboard already verifies and recollects its entire promotion before
                # consumers can use the render list, even after downstream work has run.
                if not stage.produces_media and storyboard_draw_stage(stage, self.stages) is None:
                    raise ReelError(f"Stage {stage.id!r} must produce only media or only text artifacts.")

            if stage.has_diagnostics:
                if (
                    not stage.produces_media
                    or stage.gate is None
                    or stage.foreach is not None
                    or stage.review is not None
                    or stage.gate == "g3"
                    or all(artifact.diagnostic for artifact in stage.produces.values())
                ):
                    raise ReelError(
                        f"Stage {stage.id!r} needs a non-diagnostic media output and a direct, "
                        "non-G3 stage gate to declare diagnostics."
                    )

            output_paths: list[Path] = []
            for name, artifact in stage.produces.items():
                if name == "brief" or name in producers:
                    raise ReelError(f"Stage {stage.id!r} defines a duplicate or reserved artifact {name!r}.")
                producers[name] = stage.id
                path = relative_path(artifact.path)
                # Default macOS volumes can alias both case and Unicode forms of a name.
                normalized = Path(normalize("NFD", str(path).casefold()))
                if isinstance(stage, AgentStage) and normalized.parts[0] == BLOCKED_FILENAME.casefold():
                    raise ReelError(f"Agent stage {stage.id!r} reserves {BLOCKED_FILENAME} in staging.")
                if any(
                    normalized.is_relative_to(other) or other.is_relative_to(normalized)
                    for other in output_paths
                ):
                    raise ReelError(f"Stage {stage.id!r} has overlapping artifact paths: {path}")
                output_paths.append(normalized)

        reject_foreach_reviews(self.stages)
        sorter: TopologicalSorter[str] = TopologicalSorter()
        for stage in self.stages:
            dependencies = []
            source = stage.foreach.artifact if stage.foreach else None
            if source and (source in stage.needs or source == "brief" or stage.needs_collections):
                raise ReelError(
                    f"Stage {stage.id!r} requires a separate foreach source and cannot consume collections."
                )
            inputs = [(name, False) for name in stage.needs]
            inputs.extend((name, True) for name in stage.needs_collections)
            if source:
                inputs.append((source, False))
            for name, collection in inputs:
                if name == "brief" and not collection:
                    continue
                if name not in producers:
                    raise ReelError(f"Stage {stage.id!r} needs unknown artifact {name!r}.")
                producer = stages[producers[name]]
                if collection != (producer.foreach is not None):
                    expected = "a collection" if collection else "a single artifact"
                    raise ReelError(f"Stage {stage.id!r} needs {name!r} to be {expected}.")
                if producer.produces[name].media and (
                    name == source or (isinstance(stage, AgentStage) and not is_review_stage(stage))
                ):
                    owner = "Agent stage" if isinstance(stage, AgentStage) else "Foreach stage"
                    raise ReelError(f"{owner} {stage.id!r} cannot use media artifact {name!r}.")
                if is_review_stage(producer):
                    # An approved gate freezes its review, so nothing may build on it (ADR-0017).
                    raise ReelError(
                        f"Stage {stage.id!r} needs review artifact {name!r} of review stage {producer.id!r}."
                    )
                if is_review_stage(stage) and is_log_or_blocker(name, producer.produces[name]):
                    raise ReelError(f"Review stage {stage.id!r} cannot read a log or BLOCKED.md: {name!r}.")
                dependencies.append(producer.id)
            sorter.add(stage.id, *dependencies)
        try:
            order = list(sorter.static_order())
        except CycleError as error:
            raise ReelError(f"Stage graph contains a cycle: {' -> '.join(error.args[1])}") from error
        reviews = validate_reviews(stages, producers, order)
        # Each review stage runs right after the stage it reviews, before that stage's gate.
        ordered: list[Stage] = []
        participants = {step for chain in reviews.values() for step in chain}
        for name in order:
            if name not in participants:
                ordered.append(stages[name])
                ordered.extend(stages[step] for step in reviews.get(name, ()))
        return ResolvedPipeline(
            pack_dir, tuple(ordered), agent_prompts, dependencies=available_dependencies, playback=playback
        )


class Pack(Config):
    dependencies: dict[Name, PackDependency] = Field(default_factory=dict)
    pipelines: dict[Name, Pipeline] = Field(min_length=1)
    checks: dict[Name, Check] = Field(default_factory=dict)

    def artifact_names(self) -> set[str]:
        return {
            name
            for pipeline in self.pipelines.values()
            for stage in pipeline.stages
            for name in stage.produces
        }


def dependency_digest(
    pack_dir: Path, name: str, version: str, command: tuple[str, ...], uses: tuple[str, ...]
) -> str:
    used_hashes: dict[str, tuple[str, int]] = {}
    for used_name in uses:
        try:
            used_path = resolve_used_file(pack_dir, f"Dependency {name!r}", used_name, prerequisite=True)
            with used_path.open("rb") as stream:
                executable = fstat(stream.fileno()).st_mode & 0o111
                used_hashes[used_name] = (file_digest(stream, "sha256").hexdigest(), executable)
        except OSError as error:
            raise StagePrerequisiteError(
                f"Cannot read dependency {name!r} input {used_name!r}: {error}"
            ) from error
    payload = [2, name, version, command, used_hashes]
    return sha256(dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def resolve_pack_dependencies(
    pack_dir: Path, definitions: Mapping[str, PackDependency], *, validate: bool = True
) -> dict[str, ResolvedDependency]:
    resolved: dict[str, ResolvedDependency] = {}
    for name, definition in sorted(definitions.items()):
        command = tuple(definition.command)
        uses = tuple(sorted({str(Path(path)) for path in definition.uses}))
        resolved[name] = ResolvedDependency(
            name=name,
            version=definition.version,
            command=command,
            uses=uses,
            pack_dir=pack_dir,
        )
        if validate:
            resolved[name].read_setup_digest()
    return resolved


def select_dependencies(
    owner: str, names: Iterable[str], available: Mapping[str, ResolvedDependency]
) -> dict[str, ResolvedDependency]:
    seen: set[str] = set()
    selected: dict[str, ResolvedDependency] = {}
    for name in names:
        if name in seen:
            raise ReelError(f"{owner} lists duplicate dependency {name!r}.")
        seen.add(name)
        dependency = available.get(name)
        if dependency is None:
            raise ReelError(f"{owner} uses unknown dependency {name!r}.")
        selected[name] = dependency
    return selected


@dataclass(frozen=True)
class DeclaredCheck:
    owner: str
    name: str
    directory: Path
    definition: Check
    available_dependencies: Mapping[str, ResolvedDependency] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return f"{self.label}/{self.definition.artifact}"

    def resolved_dependencies(self) -> dict[str, ResolvedDependency]:
        if isinstance(self.definition, BuiltinCheck):
            return {}
        return select_dependencies(
            f"Check {self.label}", self.definition.dependencies, self.available_dependencies
        )

    def used_files(self) -> tuple[tuple[str, Path], ...]:
        files = []
        if isinstance(self.definition, BuiltinCheck):
            return ()
        root = self.directory.resolve()
        for name in sorted(set(self.definition.uses)):
            path = self.directory / relative_path(name)
            if not path.is_file() or not path.resolve().is_relative_to(root):
                raise ReelError(f"Check {self.label} uses missing or invalid file {name!r}.")
            files.append((name, path))
        return tuple(files)

    def validate_command(self) -> None:
        if isinstance(self.definition, BuiltinCheck):
            return
        command = self.definition.command
        if not command[0] or any("\x00" in argument for argument in command):
            raise ReelError(f"Check {self.label} has an invalid command.")

    def validate(self) -> None:
        self.validate_command()
        self.used_files()
        self.resolved_dependencies()


def declared_checks(
    root: Path,
    owner: str,
    definitions: dict[str, Check],
    available_dependencies: Mapping[str, ResolvedDependency] | None = None,
) -> tuple[DeclaredCheck, ...]:
    deps = {} if available_dependencies is None else dict(available_dependencies)
    return tuple(
        DeclaredCheck(owner, name, root, definition, deps) for name, definition in sorted(definitions.items())
    )


def pack_checks(
    pack_dir: Path,
    pack: Pack,
    dependencies: Mapping[str, ResolvedDependency] | None = None,
) -> tuple[DeclaredCheck, ...]:
    deps = (
        resolve_pack_dependencies(pack_dir, pack.dependencies, validate=False)
        if dependencies is None
        else dependencies
    )
    return declared_checks(pack_dir, f"pack {pack_dir.name}", pack.checks, deps)


def validate_pack_checks(pack: Pack, checks: tuple[DeclaredCheck, ...]) -> None:
    artifacts = pack.artifact_names()
    for check in checks:
        check.validate()
        if check.definition.artifact not in artifacts:
            raise ReelError(f"Check {check.label} targets unknown artifact {check.definition.artifact!r}.")


@dataclass(frozen=True)
class ResolvedPipeline:
    pack_dir: Path
    stages: tuple[Stage, ...]
    agent_prompts: dict[str, str]
    checks: tuple[DeclaredCheck, ...] = ()
    dependencies: dict[str, ResolvedDependency] = field(default_factory=dict)
    playback: PlaybackPlan | None = None


def relative_path(value: str) -> Path:
    path = Path(value)
    invalid_character = any(category(char) == "Cc" for char in value)
    if path.is_absolute() or not path.parts or ".." in path.parts or invalid_character:
        raise ReelError(f"Expected a relative path inside its directory, got {value!r}.")
    return path


def resolve_used_file(pack_dir: Path, owner: str, name: str, *, prerequisite: bool = False) -> Path:
    used_file = pack_dir / relative_path(name)
    message = f"{owner} uses missing or invalid file {name!r}."
    try:
        resolved = used_file.resolve()
    except RuntimeError as error:
        raise ReelError(message) from error
    if not resolved.is_relative_to(pack_dir.resolve()):
        raise ReelError(message)
    try:
        regular = S_ISREG(resolved.stat().st_mode)
    except FileNotFoundError as error:
        if prerequisite:
            raise StagePrerequisiteError(message) from error
        raise ReelError(message) from error
    except NotADirectoryError as error:
        raise ReelError(message) from error
    if not regular:
        raise ReelError(message)
    return resolved


def read_agent_prompt(pack_dir: Path, stage: AgentStage) -> str:
    from reel.artifacts import open_artifact_nofollow

    root = pack_dir.resolve()
    path = resolve_used_file(pack_dir, f"Stage {stage.id!r} prompt", stage.prompt)
    fd = open_artifact_nofollow(root, path.relative_to(root))
    try:
        if not S_ISREG(fstat(fd).st_mode):
            raise ReelError(f"Stage {stage.id!r} prompt {stage.prompt!r} must be a regular file.")
        with fdopen(fd, "rb", closefd=False) as stream:
            return stream.read().decode("utf-8")
    except UnicodeDecodeError as error:
        raise ReelError(f"Stage {stage.id!r} prompt {stage.prompt!r} must be UTF-8.") from error
    finally:
        close(fd)


def load_pack(pack_dir: Path) -> Pack:
    manifest = pack_dir / "pack.yaml"
    if pack_dir.is_symlink() or manifest.is_symlink():
        raise ReelError(f"Pack directory and manifest must not use a symbolic link: {manifest}")
    if not manifest.is_file():
        raise ReelError(f"Pack manifest is missing: {manifest}")
    return Pack.read(manifest)


def resolve_pipeline(
    pack_dir: Path,
    name: str,
    pipeline: Pipeline,
    dependencies: Mapping[str, ResolvedDependency] | None = None,
) -> ResolvedPipeline:
    try:
        return pipeline.resolve(pack_dir, dependencies)
    except ReelError as error:
        raise ReelError(f"Pipeline {pack_dir.name}.{name}: {error}") from error


def load_pipeline(root: Path, qualified_name: str, *, validate_checks: bool = True) -> ResolvedPipeline:
    pack, separator, name = qualified_name.partition(".")
    if not separator:
        raise ReelError(f"Use a pack-prefixed pipeline name such as demo.text; got {qualified_name!r}.")
    validate_name(pack, "pack")
    validate_name(name, "pipeline")
    pack_dir = root / "packs" / pack
    manifest = load_pack(pack_dir)
    pipeline = manifest.pipelines.get(name)
    if pipeline is None:
        raise ReelError(f"Unknown pipeline {qualified_name!r}.")
    # Runtime fingerprints read only their own inputs. Pack installation and check validate all.
    dependencies = resolve_pack_dependencies(pack_dir, manifest.dependencies, validate=False)
    resolved = resolve_pipeline(pack_dir, name, pipeline, dependencies)
    checks = pack_checks(pack_dir, manifest, dependencies)
    if validate_checks:
        validate_pack_checks(manifest, checks)
    return replace(resolved, checks=checks)


def check_channel(root: Path) -> list[str]:
    settings_path = channel_path(root, root / "channel.yaml")
    settings = ChannelSettings.read(settings_path)
    checks = declared_checks(root, "channel", settings.checks)
    for check in checks:
        check.validate()
    try:
        pack_dirs = sorted(
            path for path in (root / "packs").iterdir() if path.is_dir() and not path.name.startswith(".")
        )
    except FileNotFoundError:
        pack_dirs = []
    if not pack_dirs:
        raise ReelError("The channel has no packs.")
    artifacts: set[str] = set()
    for pack_dir in pack_dirs:
        validate_name(pack_dir.name, "pack")
        pack = load_pack(pack_dir)
        dependencies = resolve_pack_dependencies(pack_dir, pack.dependencies)
        for name, pipeline in pack.pipelines.items():
            resolve_pipeline(pack_dir, name, pipeline, dependencies)
        validate_pack_checks(pack, pack_checks(pack_dir, pack, dependencies))
        artifacts.update(pack.artifact_names())
    return [
        f"Check {check.label} targets artifact {check.definition.artifact!r}, "
        "which no installed pack produces."
        for check in checks
        if check.definition.artifact not in artifacts
    ]
