from __future__ import annotations

from dataclasses import dataclass, field
from typing import Generic, Literal, TypeAlias, TypeVar

from pydantic import MISSING

from kora.dsl.choices import (
    ApprovalTarget,
    FailedAttempt,
    JsonType,
    MergeMode,
    RetryOn,
    RunParameters,
)
from kora.dsl.references import (
    Change,
    CommandStep,
    OptionalInput,
    Port,
    Selection,
    Step,
)
from kora.ir.json import JsonValue
from kora.ir.personal_dag import DEFAULT_RETRY


@dataclass(frozen=True, slots=True)
class Config:
    """Base for Kora's built-in declarations. Use a concrete class in graph.py.

    Pass the constructor directly at the point of use. Kora reads literal
    arguments and references without importing the file or running Python.
    """


@dataclass(frozen=True, slots=True)
class Input(Config):
    """Bind a named input to PARAMS, a producer port, select or optional.

    Input("draft", writer.summary) delivers the writer's answer under draft.
    Input order breaks ties in PickWinner and determines merge order.
    In Git graphs pass an agent change, a report or the command itself
    for a gate, e.g. Input("gate", check).
    """

    name: str
    source: RunParameters | Port | Selection | OptionalInput | Change | CommandStep


_Name = TypeVar("_Name", bound=str, covariant=True)


@dataclass(frozen=True, slots=True)
class Output(Config, Generic[_Name]):
    """Base for a named artifact declaration in a step's outputs list."""

    name: _Name


class StructuredOutput(Output[_Name]):
    """Name the JSON output described by output_schema.

    Personal and Inbox agents default to summary and transforms to output.
    A fixed feedback command requires StructuredOutput("report").
    """

    __slots__ = ()


class VcsRef(Output[Literal["change"]]):
    """Declare VcsRef("change") for the Git commit produced by a Claude step."""

    __slots__ = ()


BranchTarget: TypeAlias = Step | FailedAttempt
BranchTargets: TypeAlias = BranchTarget | list[BranchTarget] | tuple[BranchTarget, ...]


@dataclass(frozen=True, slots=True)
class Case(Config):
    """One ordered choice in branch(cases=[...], default=...).

    Kora tests the CEL expression in when and selects the first match. Pass
    one step or a group to then, e.g. Case(when="inputs.score > 0", then=publish).
    """

    when: str
    then: BranchTargets


@dataclass(frozen=True, slots=True)
class Export(Config):
    """Return a complete subgraph port, e.g. Export("result", accept.output)."""

    name: str
    source: Port


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalBindings(Config):
    """Bind a Git approval to a change and all the commands that verified it.

    Use ApprovalTarget.CHANGE for one change or ApprovalTarget.WINNER_CHANGE
    for a selection. List every gate path in gate_digests, e.g. ["inputs.gate"].
    """

    vcs_ref: ApprovalTarget
    gate_digests: list[str]


def _default_retry_on() -> list[RetryOn]:
    return [RetryOn(error.value) for error in DEFAULT_RETRY]


@dataclass(frozen=True, slots=True, kw_only=True)
class Retry(Config):
    """Repeat a failed personal agent or built-in operation with the same inputs.

    max_attempts includes the first attempt and must be 1, 2 or 3. By default,
    Retry(max_attempts=2) allows one retry for RetryOn.ATTEMPT_FAILED,
    RetryOn.ARTIFACT_INVALID, RetryOn.TIMEOUT or RetryOn.HARNESS_ERROR.
    Supply retry_on to replace that list, e.g. [RetryOn.ARTIFACT_INVALID].
    Add RetryOn.COMMAND_FAILED explicitly for a failed command. A provider limit,
    cancellation or a schema-valid wrong answer never triggers a retry.
    """

    max_attempts: Literal[1, 2, 3]
    retry_on: list[RetryOn] = field(default_factory=_default_retry_on)


@dataclass(frozen=True, slots=True, kw_only=True)
class Coding(Config):
    """Run a trusted personal step on an operator-approved Git commit.

    Provide a registered repo name and the full lowercase commit ID as rev.
    Images and SKILL.md files use paths relative to the project root. Include
    mcp=True only for projects authorized to use the owner's MCP servers.
    Commands run on the Mac without per-command approval. A fresh worktree
    keeps edits separate but does not isolate files, credentials or the network.
    """

    repo: str
    rev: str
    images: list[str] = field(default_factory=list[str])
    skills: list[str] = field(default_factory=list[str])
    mcp: bool = False


@dataclass(frozen=True, slots=True)
class Operation(Config):
    """Base for Project, Merge, CompareSets and PickWinner in a step's op argument."""


@dataclass(frozen=True, slots=True)
class Projection(Config):
    """Base for Copy, Constant and Coalesce. Each supplies one named output field."""

    name: str


@dataclass(frozen=True, slots=True)
class Copy(Projection):
    """Read a port or dotted path. Copy("text", "draft.title") requires draft.title."""

    path: str


@dataclass(frozen=True, slots=True)
class Constant(Projection):
    """Set a field to literal JSON data, e.g. Constant("action", "review")."""

    value: JsonValue


@dataclass(frozen=True, slots=True)
class Coalesce(Projection):
    """Read the one active input among paths on distinct branch ports.

    Coalesce("text", ["a.text", "b.text"]) fails if neither or both ports arrive.
    """

    paths: list[str]


@dataclass(frozen=True, slots=True)
class Project(Operation):
    """Build an object from 1 to 128 distinct Copy, Constant or Coalesce fields.

    Project([Copy("title", "draft.title"), Constant("version", 1)]) reads
    draft.title and adds a fixed version. Each field must fit output_schema.
    """

    fields: list[Copy | Constant | Coalesce]


@dataclass(frozen=True, slots=True, kw_only=True)
class Merge(Operation):
    """Merge arrays in input order into field (default "items").

    MergeMode.CONCAT keeps repeats unless dedup_by selects a key, in which
    case the first record per key wins. UNION keeps first occurrences and
    INTERSECT requires membership in every list. coverage names a separate
    reference input whose IDs must occur exactly once before deduplication.
    Set id only with coverage. group_count and distinct_count count fields
    in the resulting rows.
    """

    mode: MergeMode
    field: str = "items"
    dedup_by: str | MISSING = MISSING
    coverage: str | MISSING = MISSING
    id: str | MISSING = MISSING
    group_count: str | MISSING = MISSING
    distinct_count: str | MISSING = MISSING


@dataclass(frozen=True, slots=True, kw_only=True)
class CompareSets(Operation):
    """Compare two arrays by unique string ID, ignoring all other record fields.

    Set id to the path of the record key. The result contains both, left_only,
    right_only and conflicts.
    """

    id: str = "id"


@dataclass(frozen=True, slots=True, kw_only=True)
class PickWinner(Operation):
    """Choose the highest of at least two scores. The first input wins a tie.

    Use numbers directly or set score to a numeric field path on each record.
    The result contains the winning port name and score.
    """

    score: str = "score"


@dataclass(frozen=True, slots=True)
class Property(Config):
    """Name a property or definition.

    Example: Property("id", Schema(type=JsonType.STRING)).
    """

    name: str
    schema: Schema | bool


@dataclass(frozen=True, slots=True)
class Dependency(Config):
    """Require sibling properties when the named property is present."""

    name: str
    required: list[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class Schema(Config):
    """Describe a JSON Schema when a BaseModel cannot express its exact shape.

    Schema(type=JsonType.OBJECT) allows extra keys. Supply a list of Property objects
    for properties or defs, and list mandatory names in required. Use nested
    Schema objects or booleans for items and additional_properties.
    Snake case names map to JSON Schema keywords, e.g. min_length to minLength,
    defs to $defs and ref to $ref. Use local references only.
    """

    type: JsonType | list[JsonType] | MISSING = MISSING
    properties: list[Property] | MISSING = MISSING
    required: list[str] | MISSING = MISSING
    additional_properties: Schema | bool | MISSING = MISSING
    items: Schema | bool | MISSING = MISSING
    prefix_items: list[Schema | bool] | MISSING = MISSING
    enum: list[JsonValue] | MISSING = MISSING
    const: JsonValue | MISSING = MISSING
    default: JsonValue | MISSING = MISSING
    title: str | MISSING = MISSING
    description: str | MISSING = MISSING
    examples: list[JsonValue] | MISSING = MISSING
    min_length: int | MISSING = MISSING
    max_length: int | MISSING = MISSING
    minimum: float | MISSING = MISSING
    maximum: float | MISSING = MISSING
    exclusive_minimum: float | MISSING = MISSING
    exclusive_maximum: float | MISSING = MISSING
    multiple_of: float | MISSING = MISSING
    min_items: int | MISSING = MISSING
    max_items: int | MISSING = MISSING
    unique_items: bool | MISSING = MISSING
    contains: Schema | bool | MISSING = MISSING
    min_contains: int | MISSING = MISSING
    max_contains: int | MISSING = MISSING
    min_properties: int | MISSING = MISSING
    max_properties: int | MISSING = MISSING
    property_names: Schema | bool | MISSING = MISSING
    dependent_required: list[Dependency] | MISSING = MISSING
    dependent_schemas: list[Property] | MISSING = MISSING
    all_of: list[Schema | bool] | MISSING = MISSING
    any_of: list[Schema | bool] | MISSING = MISSING
    one_of: list[Schema | bool] | MISSING = MISSING
    not_: Schema | bool | MISSING = MISSING
    if_: Schema | bool | MISSING = MISSING
    then: Schema | bool | MISSING = MISSING
    else_: Schema | bool | MISSING = MISSING
    schema: str | MISSING = MISSING
    id: str | MISSING = MISSING
    ref: str | MISSING = MISSING
    defs: list[Property] | MISSING = MISSING
    anchor: str | MISSING = MISSING
    dynamic_ref: str | MISSING = MISSING
    dynamic_anchor: str | MISSING = MISSING
    comment: str | MISSING = MISSING
    format: str | MISSING = MISSING
    content_encoding: str | MISSING = MISSING
    content_media_type: str | MISSING = MISSING
    content_schema: Schema | bool | MISSING = MISSING
    read_only: bool | MISSING = MISSING
    write_only: bool | MISSING = MISSING
    deprecated: bool | MISSING = MISSING
