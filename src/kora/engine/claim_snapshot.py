from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import cast

from pydantic import MISSING
from sqlalchemy import event, select
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_snapshot_reads import (
    POLICY_ROW_BYTES,
    PRICE_ROW_BYTES,
    AcquiredClaimPolicy,
    AcquiredClaimPrice,
    acquire_claim_policy,
    acquire_claim_price,
)
from kora.db.claim_source_values import ClaimSourcesRejected, decode_claim_source
from kora.db.claim_sources import (
    AcquiredClaimSources,
    ClaimSourceBinding,
    ClaimSourceReadLimits,
    acquire_claim_sources,
)
from kora.db.connection import (
    SNAPSHOT_NATIVE_ERRORS,
    Database,
    DatabaseSnapshotRejected,
    require_snapshot_time,
)
from kora.db.dependency_reads import current_body
from kora.db.first_claim_basis import FirstClaimBasis, require_sqlite_claim_catalog
from kora.db.graph_resource_owner_reads import AcquiredGraphResourceOwners
from kora.db.graph_version_reads import AcquiredGraphVersion
from kora.db.run_input_reads import (
    RunInputField,
    RunInputReadLimits,
    acquire_run_input_on_connection,
)
from kora.db.tables import attempt, graph_version, node_instance
from kora.engine.attempt_inputs import read_attempt_inputs, split_attempt_inputs
from kora.engine.attempt_publication import inputs_current
from kora.engine.claim_material import (
    PreparedClaimMaterial,
    RuntimeSelector,
    claim_scope,
    prepare_claim_material,
)
from kora.engine.claim_sources import DecodedClaimSources, decode_claim_sources
from kora.engine.graph_execution_contract import (
    ExecutionContractReadLimits,
    check_detached_execution_contract,
    execution_contract_read_reservation,
)
from kora.engine.graph_resource_references import (
    GraphResourceScope,
    NativeGraphResourceTransport,
)
from kora.engine.graph_snapshot import GraphSnapshotLimits, acquire_graph_snapshot
from kora.engine.graph_types import decode_admitted_object, read_document
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT
from kora.engine.retry_history import personal_retry_policy, retry_history_current
from kora.engine.retry_models import NodeRetryPolicyFacts
from kora.engine.run_input_reads import ReadRunInput
from kora.engine.run_input_values import decode_run_input_value
from kora.engine.start_records import MAX_PARAMS_BYTES
from kora.engine.team_execution import TeamExecution, supported_attempt_policy
from kora.ir.checked_review import checked_review
from kora.ir.cost import PriceRevision
from kora.ir.document import GraphDocument
from kora.ir.graph_json import ObjectReader, TextBudget
from kora.ir.inbox import inbox_step
from kora.ir.json import JsonObject
from kora.ir.personal_dag import personal_node, supported_dag
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import raise_safe
from kora.protocols.worker_claim_policy import prepare_claim_policy
from kora.protocols.worker_claim_wire import PreparedClaimPart

ACQUIRED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.claim_snapshot.acquired",
        COMPONENT,
        Level.DEBUG,
        "claim snapshot acquisition completed",
        {"acquired": FieldKind.BOOLEAN},
    )
)


class UnsupportedTeamPolicy(ClaimSourcesRejected):
    pass


class RetryHistoryUnavailable(ClaimSourcesRejected):
    pass


@dataclass(frozen=True, slots=True)
class ClaimSnapshotLimits:
    graph: ExecutionContractReadLimits
    inputs: RunInputReadLimits
    sources: ClaimSourceReadLimits
    graph_native_bytes: int
    owner_text_bytes: int
    native_bytes: int
    raw_bytes: int

    def admit(self, *, extra_bytes: int = 0) -> None:
        if any(
            type(value) is not int or not 0 < value <= maximum
            for value, maximum in (
                (self.inputs.parent, 2**63 - 1),
                (self.inputs.projection, MAX_PARAMS_BYTES),
                (self.inputs.params, MAX_PARAMS_BYTES),
            )
        ):
            raise ClaimSourcesRejected()
        execution_contract_read_reservation(self.graph)
        if any(
            type(value) is not int or value <= 0
            for value in (
                self.graph_native_bytes,
                self.owner_text_bytes,
                self.native_bytes,
                self.raw_bytes,
            )
        ):
            raise ClaimSourcesRejected()
        fixed = PRICE_ROW_BYTES + POLICY_ROW_BYTES + self.owner_text_bytes + 4096
        native = (
            fixed
            + self.graph_native_bytes
            + self.inputs.parent
            + self.inputs.projection
            + self.inputs.params
            + self.sources.run_row
            + self.sources.node_row
            + self.sources.attempt_row
            + sum(field.native for field in self.sources.fields)
        )
        raw = (
            fixed
            + 4 * self.graph.identity.max_encoded_bytes
            + self.graph.physical_input_bytes
            + self.inputs.params
            + sum(field.transport for field in self.sources.fields)
        )
        if (
            extra_bytes < 0
            or native + extra_bytes > self.native_bytes
            or raw + extra_bytes > self.raw_bytes
        ):
            raise ClaimSourcesRejected()


@dataclass(frozen=True, slots=True, repr=False)
class AcquiredClaimSnapshot:
    graph: AcquiredGraphVersion
    physical: NativeGraphResourceTransport
    owners: AcquiredGraphResourceOwners
    params: bytes
    sources: AcquiredClaimSources
    price: AcquiredClaimPrice
    policy: AcquiredClaimPolicy | None


@dataclass(frozen=True, slots=True, repr=False)
class PreparedClaimSnapshot:
    material: PreparedClaimMaterial
    policy: PreparedClaimPart
    sources: DecodedClaimSources
    policy_revision: int | None
    team: TeamExecution | None = None
    consumed: tuple[tuple[str, str], ...] = ()
    has_subgraph: bool = False
    draft: bool = False
    retry_policy: NodeRetryPolicyFacts | None = None


async def claim_inputs_current(
    connection: AsyncConnection,
    snapshot: PreparedClaimSnapshot,
    *,
    number: int,
    cleanup: bool = False,
    replay: bool = False,
) -> bool:
    binding = snapshot.sources.binding
    body, run_id = binding.body, binding.run.run_id
    material = snapshot.material
    retry = snapshot.retry_policy
    if retry is None and snapshot.team is None and number > 1:
        retry = personal_retry_policy(MISSING)
    check_retry = (
        retry is not None and not cleanup and (number > 1 or retry.max_attempts > 1)
    )
    if body is not None or snapshot.has_subgraph or snapshot.draft or check_retry:
        node = node_instance.c
        owner = (
            select(node.id)
            .join(attempt, attempt.c.node_instance_id == node.id)
            .where(
                node.id == binding.node_id,
                node.run_id == run_id,
                node.node_path == binding.node_path,
                node.top_level.is_(body is None),
                node.subgraph_attempt == (body.number if body is not None else 1),
                node.current_attempt_id == binding.attempt_id,
                node.consumed_versions
                == (
                    dict(snapshot.consumed)
                    if body is not None or snapshot.draft
                    else {}
                ),
                attempt.c.id == binding.attempt_id,
                attempt.c.input_bindings == snapshot.sources.values["input_bindings"],
                select(graph_version.c.id)
                .where(
                    graph_version.c.id == binding.run.version_id,
                    graph_version.c.graph_id == binding.run.graph_id,
                    graph_version.c.execution_contract_digest
                    == material.identity.contract_digest,
                )
                .exists(),
            )
        )
        if not cleanup:
            owner = owner.where(current_body(run_id, body))
        if check_retry and retry is not None:
            owner = owner.where(
                node.attempt_count == number, attempt.c.number == number
            )
            if not await retry_history_current(
                connection,
                binding.run.namespace_id,
                binding.node_id,
                number,
                snapshot.sources.values["input_bindings"],
                retry,
                personal=snapshot.team is None,
            ):
                if replay:
                    raise RetryHistoryUnavailable()
                return False
        if not await connection.scalar(owner):
            return False
        if cleanup and not snapshot.draft:
            return True
    return await inputs_current(
        connection,
        run_id,
        material.published_inputs,
        material.gates,
        body,
        draft_contract=material.identity.contract_digest if snapshot.draft else None,
    )


async def acquire_claim_snapshot_sources(
    owner: Database | AsyncConnection,
    binding: ClaimSourceBinding,
    limits: ClaimSnapshotLimits,
    *,
    deadline: float,
) -> AcquiredClaimSnapshot:
    def before_statement(connection: Connection, *arguments: object) -> None:
        require_snapshot_time(deadline)

    checkout = (
        owner.read_snapshot(deadline=deadline)
        if isinstance(owner, Database)
        else nullcontext(owner)
    )
    async with checkout as connection:
        event.listen(
            connection.sync_connection, "before_cursor_execute", before_statement
        )
        try:
            if isinstance(owner, Database):
                await require_sqlite_claim_catalog(connection)
            sources = await acquire_claim_sources(connection, binding, limits.sources)
            if sources is None:
                raise ClaimSourcesRejected()
            scope = binding.run
            graph = await acquire_graph_snapshot(
                connection,
                GraphResourceScope(
                    scope.namespace_id, scope.graph_id, scope.version_id
                ),
                GraphSnapshotLimits(
                    limits.graph, limits.graph_native_bytes, limits.owner_text_bytes
                ),
            )
            params = await acquire_run_input_on_connection(
                connection, binding.run, RunInputField.PARAMS, limits.inputs
            )
            if params is None:
                raise ClaimSourcesRejected()
            price = await acquire_claim_price(
                connection, binding.run.namespace_id, binding.price_table_id
            )
            if (sources.values[1] is None) != (sources.values[2] is None):
                raise ClaimSourcesRejected()
            policy = (
                await acquire_claim_policy(connection, binding.run.namespace_id)
                if sources.values[1] is None
                else None
            )
            result = AcquiredClaimSnapshot(
                graph.graph,
                graph.physical,
                graph.owners,
                params,
                sources,
                price,
                policy,
            )
        finally:
            event.remove(
                connection.sync_connection,
                "before_cursor_execute",
                before_statement,
            )
    return result


async def acquire_claim_snapshot(
    database: Database,
    binding: ClaimSourceBinding,
    limits: ClaimSnapshotLimits,
    *,
    deadline: float,
) -> AcquiredClaimSnapshot:
    try:
        with observe_claim_snapshot():
            limits.admit()
            return await acquire_claim_snapshot_sources(
                database, binding, limits, deadline=deadline
            )
    except (ValueError, DatabaseSnapshotRejected, *SNAPSHOT_NATIVE_ERRORS):
        del database, binding, limits
        raise_safe(ClaimSourcesRejected())


@contextmanager
def observe_claim_snapshot() -> Generator[None]:
    acquired = False
    try:
        yield
        acquired = True
    finally:
        diagnostics = current_diagnostics()
        if diagnostics is not None:
            diagnostics.logger(COMPONENT).emit(ACQUIRED, acquired=acquired)


def _native_object(payload: bytes, encoding: str) -> JsonObject:
    value = decode_claim_source(payload, encoding)
    if not isinstance(value, dict):
        raise ClaimSourcesRejected()
    return value


def _prepare_claim_snapshot(
    acquired: AcquiredClaimSnapshot,
    pin: GraphVersionPin,
    selection: RuntimeSelector,
    limits: ClaimSnapshotLimits,
    basis: FirstClaimBasis | None,
    team: TeamExecution | None,
) -> PreparedClaimSnapshot:
    binding = acquired.sources.binding
    scope = binding.run
    checked = check_detached_execution_contract(
        acquired.graph,
        pin,
        GraphResourceScope(scope.namespace_id, scope.graph_id, scope.version_id),
        acquired.physical,
        acquired.owners,
        limits=limits.graph,
    )
    params = ReadRunInput(
        scope,
        RunInputField.PARAMS,
        decode_run_input_value(acquired.params, max_bytes=limits.inputs.params),
    )
    sources = decode_claim_sources(acquired.sources)
    encoding = acquired.sources.encoding
    price = PriceRevision.model_validate(
        {
            "id": binding.price_table_id,
            "namespace_id": acquired.price.namespace_id,
            "effective_from": acquired.price.effective_from.decode(encoding),
            "version": 1,
            "normalization_version": 1,
            "prices": _native_object(acquired.price.prices, encoding),
        }
    )
    raw = decode_admitted_object(checked.canonical_ir)
    nodes = cast(JsonObject, cast(JsonObject, raw["graph"])["nodes"])
    has_subgraph = any(
        isinstance(node, dict) and node.get("kind") == "subgraph"
        for node in nodes.values()
    )
    if (
        team is not None
        and team.namespace_id is not None
        and (
            team.namespace_id != scope.namespace_id
            or (
                team.local_team and not team.supports(GraphDocument.model_validate(raw))
            )
            or (
                not team.local_team
                and len(nodes) != 1
                and inbox_step(nodes) is None
                and not (
                    team.checked_reviews
                    and binding.node_path == "classify"
                    and checked_review(GraphDocument.model_validate(raw)) is not None
                )
            )
            or (not team.local_team and "subgraphs" in cast(JsonObject, raw["graph"]))
            or "secrets" in raw
        )
    ):
        raise ClaimSourcesRejected()
    if binding.body is not None:
        body, _ = claim_scope(cast(JsonObject, raw["graph"]), binding.body)
        nodes = cast(JsonObject, body["nodes"])
    node = nodes.get(
        binding.node_path.rpartition(".")[2] if binding.body else binding.node_path
    )
    if not isinstance(node, dict):
        raise ClaimSourcesRejected()
    declarations = cast(JsonObject, node.get("inputs", {}))
    general = False
    retry_policy = None
    if (team is None or team.local_team) and declarations:
        document = read_document(
            checked.canonical_ir, TextBudget(len(checked.canonical_ir))
        )
        general = supported_dag(document.graph)
        if general:
            declared = personal_node(document.graph, binding.node_path)
            if declared is None:
                raise ClaimSourcesRejected()
            retry_policy = personal_retry_policy(declared.retry)
    artifacts, parameters = split_attempt_inputs(
        declarations, params, personal_dag=general
    )
    draft = general and bool(artifacts)
    inputs = read_attempt_inputs(sources.values["input_bindings"], artifacts)
    material = prepare_claim_material(
        checked,
        params,
        binding.node_path,
        inputs.claim_map() | parameters,
        price,
        selection,
        basis,
        team=team,
        body=binding.body,
    )
    if acquired.policy is not None:
        policy_revision = acquired.policy.revision
        latest = _native_object(acquired.policy.payload, encoding)
        if (
            team is not None
            and team.namespace_id is not None
            and not supported_attempt_policy(latest, installed_team=True)
        ):
            raise UnsupportedTeamPolicy()
        policy = prepare_claim_policy(latest, policy_revision, material.node_policy)
    else:
        saved = sources.values["execution_policy"]
        if not isinstance(saved, dict) or set(saved) != {
            "namespace_revision",
            "values",
            "semantics",
        }:
            raise ClaimSourcesRejected()
        values = saved["values"]
        if (
            not isinstance(values, dict)
            or set(values) != {"namespace", "node"}
            or not isinstance(values["namespace"], dict)
            or type(saved["namespace_revision"]) is not int
        ):
            raise ClaimSourcesRejected()
        policy = prepare_claim_policy(
            values["namespace"], saved["namespace_revision"], material.node_policy
        )
        if (
            ObjectReader(policy.payload.decode("utf-8")).object()["execution_policy"]
            != saved
        ):
            raise ClaimSourcesRejected()
        policy_revision = None
    consumed = tuple(
        (entry.name, entry.artifact_version_id)
        for entry in inputs.entries
        if entry.artifact_version_id is not None
    )
    return PreparedClaimSnapshot(
        material,
        policy,
        sources,
        policy_revision,
        team,
        consumed,
        has_subgraph,
        draft=draft,
        retry_policy=retry_policy,
    )


def prepare_claim_snapshot(
    acquired: AcquiredClaimSnapshot,
    pin: GraphVersionPin,
    selection: RuntimeSelector,
    limits: ClaimSnapshotLimits,
    basis: FirstClaimBasis | None = None,
    *,
    team: TeamExecution | None = None,
) -> PreparedClaimSnapshot:
    try:
        return _prepare_claim_snapshot(acquired, pin, selection, limits, basis, team)
    except UnsupportedTeamPolicy:
        raise
    except (ValueError, KeyError, TypeError):
        del acquired, pin, selection, limits
        raise_safe(ClaimSourcesRejected())
