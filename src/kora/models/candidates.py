from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from kora.models.errors import WireRecord
from kora.models.graphs import DeployRequest, Sha256Hex
from kora.models.launchable_graphs import GraphName, VersionId
from kora.models.run_events import ULID_PATTERN
from kora.models.team_admin import UlidId
from kora.protocols.identity import Instant

Revision = Annotated[StrictInt, Field(ge=1, le=2147483647)]
MAX_CANDIDATES = 32


class StageCandidate(DeployRequest):
    expected_revision: Revision


class Candidate(WireRecord):
    candidate_id: Annotated[StrictStr, Field(pattern=f"^rc_{ULID_PATTERN}$")]
    graph: GraphName
    number: Revision
    registered_revision: Revision
    author_id: UlidId
    created_at: Instant
    ir_digest: Sha256Hex
    execution_contract_digest: Sha256Hex
    deployment_digest: Sha256Hex
    source_digest: Sha256Hex | None


class CandidateStatus(WireRecord):
    namespace_id: UlidId
    graph_id: UlidId
    graph: GraphName
    default_version: VersionId
    revision: Annotated[StrictInt, Field(ge=0, le=2147483647)]
    mode: Literal["unprotected", "protected", "locked"]
    suite_digest: Sha256Hex | None
    rules_digest: Sha256Hex | None
    can_stage: StrictBool
    decision_maker: StrictBool
    candidates: tuple[Candidate, ...] = Field(max_length=MAX_CANDIDATES)
