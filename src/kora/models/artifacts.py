from typing import Annotated, Literal, Self

from pydantic import (
    Field,
    PlainValidator,
    StrictBool,
    StrictInt,
    StrictStr,
    WithJsonSchema,
    model_validator,
)
from pydantic_core import PydanticCustomError

from kora.ir.json import (
    CanonicalBudget,
    JsonShapeError,
    JsonValue,
    parse_value,
)
from kora.models.errors import WireRecord
from kora.models.run_events import (
    CURSOR_BYTES,
    CURSOR_PATTERN,
    DEFAULT_LIMIT,
    ULID_PATTERN,
    AttemptIdentity,
    EventNodePath,
    NodeIdentity,
    RunIdentity,
)
from kora.protocols.identity import Instant, Sha256

ARTIFACT_PAGE_BYTES: int = 1024 * 1024
ARTIFACT_DETAIL_BYTES: int = 1024 * 1024
ARTIFACT_PREVIEW_MAX_BYTES: int = 16_384
ARTIFACT_METADATA_JSON_MAX_BYTES: int = 16_384
ARTIFACT_JSON_MAX_DEPTH: int = 32
ARTIFACT_DEFAULT_LIMIT: int = DEFAULT_LIMIT
ARTIFACT_MAX_LIMIT: int = DEFAULT_LIMIT

ArtifactIdentity = Annotated[StrictStr, Field(pattern=f"^art_{ULID_PATTERN}$")]
ArtifactLimit = Annotated[StrictInt, Field(ge=1, le=ARTIFACT_MAX_LIMIT)]
ArtifactCursor = Annotated[
    StrictStr, Field(max_length=CURSOR_BYTES, pattern=CURSOR_PATTERN)
]
ArtifactName = Annotated[
    StrictStr, Field(min_length=1, max_length=255, pattern=r"^[^\x00]+$")
]
ArtifactStatus = Literal["published"]
ArtifactSize = Annotated[StrictInt, Field(ge=0)]
LineageDirection = Literal["upstream", "downstream"]
PreviewSource = Literal["inline", "derived_payload"]


def _bounded_json(value: object, limit: int, field_name: str) -> JsonValue:
    try:
        return parse_value(value, ARTIFACT_JSON_MAX_DEPTH, 1, CanonicalBudget(limit))
    except JsonShapeError:
        raise PydanticCustomError(
            "artifact_json_limit",
            "{field} exceeds its JSON shape or byte limit.",
            {"field": field_name},
        ) from None


def _validate_metadata_json(value: object) -> JsonValue:
    return _bounded_json(value, ARTIFACT_METADATA_JSON_MAX_BYTES, "metadata")


def _validate_preview_json(value: object) -> JsonValue:
    if value is None:
        return None
    return _bounded_json(value, ARTIFACT_PREVIEW_MAX_BYTES, "preview")


MetadataJson = Annotated[
    object,
    PlainValidator(_validate_metadata_json),
    WithJsonSchema({}),
]
PreviewJson = Annotated[
    object | None,
    PlainValidator(_validate_preview_json),
    WithJsonSchema({}),
]


class ArtifactSummary(WireRecord):
    id: ArtifactIdentity
    run_id: RunIdentity
    node_instance_id: NodeIdentity
    node_path: EventNodePath | None = None
    attempt_id: AttemptIdentity | None
    output_name: ArtifactName
    type_name: ArtifactName
    contract_digest: Sha256
    digest: Sha256
    payload_digest: Sha256
    size: ArtifactSize
    status: ArtifactStatus
    payload_state: ArtifactName
    worker_id: ArtifactName | None
    image_digest: ArtifactName | None
    created_at: Instant
    updated_at: Instant


class ArtifactPage(WireRecord):
    items: tuple[ArtifactSummary, ...] = Field(max_length=ARTIFACT_MAX_LIMIT)
    next_cursor: ArtifactCursor | None
    observed_at: Instant


class ArtifactDetail(ArtifactSummary):
    validation_result: MetadataJson
    digest_selection: MetadataJson
    preview_source: PreviewSource | None
    preview: PreviewJson
    preview_truncated: StrictBool
    preview_redacted: StrictBool

    @model_validator(mode="after")
    def require_bounded_detail(self) -> Self:
        _bounded_json(
            self.validation_result,
            ARTIFACT_METADATA_JSON_MAX_BYTES,
            "validation_result",
        )
        _bounded_json(
            self.digest_selection,
            ARTIFACT_METADATA_JSON_MAX_BYTES,
            "digest_selection",
        )
        if self.preview_redacted:
            if (
                self.preview is not None
                or self.preview_truncated
                or self.preview_source is not None
            ):
                raise PydanticCustomError(
                    "artifact_preview_redacted",
                    "A redacted artifact detail must omit preview data.",
                )
        elif self.preview_source is None:
            if self.preview is not None or self.preview_truncated:
                raise PydanticCustomError(
                    "artifact_preview_absent",
                    "An artifact without a preview source must omit preview data.",
                )
        elif self.preview_truncated:
            if self.preview is not None:
                raise PydanticCustomError(
                    "artifact_preview_truncated",
                    "A truncated artifact preview must omit inline preview data.",
                )
        else:
            _bounded_json(self.preview, ARTIFACT_PREVIEW_MAX_BYTES, "preview")
        return self


class LineageEdge(WireRecord):
    artifact_version_id: ArtifactIdentity
    input_name: ArtifactName
    consumed_artifact_version_id: ArtifactIdentity
    relation: ArtifactName
    artifact: ArtifactSummary
    created_at: Instant


class LineagePage(WireRecord):
    artifact_id: ArtifactIdentity
    direction: LineageDirection
    items: tuple[LineageEdge, ...] = Field(max_length=ARTIFACT_MAX_LIMIT)
    next_cursor: ArtifactCursor | None
    observed_at: Instant

    @model_validator(mode="after")
    def require_consistent_edges(self) -> Self:
        for edge in self.items:
            if self.direction == "upstream":
                matches = (
                    edge.artifact_version_id == self.artifact_id
                    and edge.artifact.id == edge.consumed_artifact_version_id
                )
            else:
                matches = (
                    edge.consumed_artifact_version_id == self.artifact_id
                    and edge.artifact.id == edge.artifact_version_id
                )
            if not matches:
                raise PydanticCustomError(
                    "lineage_edge_mismatch",
                    "Lineage edge does not match anchor artifact or direction.",
                )
        return self


class ArtifactsQuery(WireRecord):
    limit: ArtifactLimit = ARTIFACT_DEFAULT_LIMIT
    cursor: ArtifactCursor | None = None


class LineageQuery(WireRecord):
    direction: LineageDirection
    limit: ArtifactLimit = ARTIFACT_DEFAULT_LIMIT
    cursor: ArtifactCursor | None = None
