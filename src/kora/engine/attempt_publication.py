from dataclasses import dataclass

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text
from kora.db.dependency_reads import (
    BodyIteration,
    current_body,
    selected_group,
    selected_target,
)
from kora.db.identifiers import IDENTIFIER_LENGTH, is_identifier
from kora.db.tables import artifact_version, attempt, node_instance
from kora.db.types import DIGEST_LENGTH
from kora.engine.readiness import (
    ExportSource,
    PreparedReadiness,
    ReadinessInput,
    ReadinessNode,
)
from kora.protocols.worker_claim_wire import ClaimWireRejected


@dataclass(frozen=True, slots=True)
class PublishedInput:
    producer: str
    producer_kind: str
    output: str
    type_name: str
    version_id: str
    contract_digest: str
    invariant: bool = False
    export: ExportSource | None = None


async def published_input(
    connection: AsyncConnection,
    run_id: str,
    producer: str,
    producer_kind: str,
    output: str,
    type_name: str,
    body: BodyIteration | None = None,
    invariant: bool = False,
    export: ExportSource | None = None,
) -> PublishedInput | None:
    node, active, artifact = node_instance.c, attempt.c, artifact_version.c
    number = 1 if body is None or invariant else body.number
    if producer_kind == "subgraph":
        if body is not None or export is None:
            return None
        wrapper = node_instance.alias("export_owner").c
        source = and_(
            wrapper.run_id == run_id,
            wrapper.node_path == producer,
            wrapper.kind == "subgraph",
            wrapper.top_level.is_(True),
            wrapper.status == "succeeded",
            wrapper.current_attempt_id.is_(None),
            wrapper.consumed_versions[output].as_string() == artifact.id,
            node.top_level.is_(False),
            node.subgraph_attempt == wrapper.subgraph_attempt,
            node.node_path
            == producer
            + "@"
            + cast(wrapper.subgraph_attempt, String)
            + "."
            + export.node,
            node.kind == export.kind,
            artifact.output_name == export.port,
            artifact.validation_result["outcome"].as_string() == "valid",
        )
    else:
        source = and_(
            current_body(run_id, body),
            node.node_path
            == (producer if body is None else f"{body.wrapper}@{number}.{producer}"),
            node.kind == producer_kind,
            node.top_level.is_(body is None),
            node.subgraph_attempt == number,
            artifact.output_name == output,
        )
    statement = (
        select(
            bounded_text(connection, artifact.id, IDENTIFIER_LENGTH),
            bounded_text(connection, artifact.contract_digest, DIGEST_LENGTH),
            and_(
                artifact.run_id == run_id,
                artifact.attempt_id == active.id,
                artifact.worker_id == active.worker_id,
                artifact.type_name == type_name,
                artifact.status == "published",
                artifact.payload_state == "present",
            ).label("valid"),
        )
        .select_from(
            node_instance.join(
                attempt,
                and_(
                    active.id == node.current_attempt_id,
                    active.node_instance_id == node.id,
                ),
            ).join(artifact_version, artifact.node_instance_id == node.id)
        )
        .where(
            node.run_id == run_id,
            source,
            node.status == "succeeded",
            active.status == "succeeded",
        )
        .limit(2)
    )
    rows = (await connection.execute(statement)).mappings().all()
    if len(rows) != 1:
        return None
    row = rows[0]
    version, digest = row["id"], row["contract_digest"]
    if (
        row["valid"] is not True
        or not isinstance(version, str)
        or not is_identifier(version)
        or not isinstance(digest, str)
    ):
        return None
    return PublishedInput(
        producer, producer_kind, output, type_name, version, digest, invariant, export
    )


async def read_published_inputs(
    connection: AsyncConnection,
    run_id: str,
    readiness: PreparedReadiness,
    node: ReadinessNode,
) -> dict[str, PublishedInput]:
    kinds = {entry.path: entry.kind for entry in readiness.nodes}
    published: dict[str, PublishedInput] = {}
    for entry in node.inputs:
        if entry.producer == "$params":
            continue
        if entry.output is None or entry.producer not in kinds:
            raise ClaimWireRejected()
        saved = await published_input(
            connection,
            run_id,
            entry.producer,
            kinds[entry.producer],
            entry.output,
            entry.type_name,
            node.body,
            entry.invariant,
            entry.export,
        )
        if saved is not None:
            published[entry.name] = saved
        elif not entry.optional:
            raise ClaimWireRejected()
    return published


@dataclass(frozen=True, slots=True)
class BranchGate:
    owner: str
    target: str
    input_name: str
    branch_input: tuple[str, str, str, bool] | None = None
    sources: tuple[ReadinessInput, ...] = ()
    choices: tuple[tuple[str, ...], ...] = ()


async def current_branch_selection(
    connection: AsyncConnection,
    run_id: str,
    owner: str,
    choices: tuple[tuple[str, ...], ...],
    sources: tuple[ReadinessInput, ...],
) -> tuple[str, ...] | None:
    versions: dict[str, str] = {}
    for source in sources:
        if source.producer_kind is None or source.output is None:
            return None
        published = await published_input(
            connection,
            run_id,
            source.producer,
            source.producer_kind,
            source.output,
            source.type_name,
            export=source.export,
        )
        if published is None:
            return None
        versions[source.name] = published.version_id
    return await selected_group(connection, run_id, owner, choices, consumed=versions)


async def _gate_current(
    connection: AsyncConnection,
    run_id: str,
    inputs: tuple[PublishedInput, ...],
    gate: BranchGate,
    body: BodyIteration | None,
) -> bool:
    if gate.sources:
        group = await current_branch_selection(
            connection, run_id, gate.owner, gate.choices, gate.sources
        )
        return group is not None and gate.target in group
    branch_inputs = inputs
    if body is not None:
        if gate.branch_input is None:
            return False
        name, kind, output, invariant = gate.branch_input
        published = await published_input(
            connection, run_id, name, kind, output, "StructuredOutput", body, invariant
        )
        if published is None:
            return False
        branch_inputs = (published,)
    if (
        len(branch_inputs) != 1
        or await selected_target(
            connection,
            run_id,
            gate.owner,
            (gate.target,),
            consumed={gate.input_name: branch_inputs[0].version_id},
            source=(branch_inputs[0].producer, branch_inputs[0].output)
            if body
            else None,
            body=body,
            invariant=branch_inputs[0].invariant,
        )
        != gate.target
    ):
        return False
    return True


async def inputs_current(
    connection: AsyncConnection,
    run_id: str,
    inputs: tuple[PublishedInput, ...],
    gates: tuple[BranchGate, ...] = (),
    body: BodyIteration | None = None,
    *,
    draft_contract: str | None = None,
) -> bool:
    if draft_contract is not None:
        for item in inputs:
            if not await draft_current(connection, run_id, item, draft_contract):
                return False
    for gate in gates:
        if not await _gate_current(connection, run_id, inputs, gate, body):
            return False
    for item in inputs:
        if (
            await published_input(
                connection,
                run_id,
                item.producer,
                item.producer_kind,
                item.output,
                item.type_name,
                body,
                item.invariant,
                item.export,
            )
            != item
        ):
            return False
    return True


async def draft_current(
    connection: AsyncConnection, run_id: str, item: PublishedInput, contract: str
) -> bool:
    if item.producer_kind == "subgraph":
        if item.export is None:
            return False
        item = PublishedInput(
            item.producer,
            item.export.kind,
            item.export.port,
            item.type_name,
            item.version_id,
            item.contract_digest,
        )
    agent = item.producer_kind == "agent"
    change = item.type_name == "VcsRef" and item.output == "change" and agent
    summary = artifact_version.c
    session = artifact_version.alias("session").c
    validation = summary.validation_result
    statement = (
        select(1)
        .where(
            summary.id == item.version_id,
            summary.run_id == run_id,
            summary.output_name == item.output,
            summary.type_name == ("VcsRef" if change else "StructuredOutput"),
            summary.digest == summary.payload_digest,
            validation["outcome"].as_string() == "valid",
            validation["execution_contract_digest"].as_string() == contract,
            validation["attempt_id"].as_string() == summary.attempt_id,
            validation["worker_id"].as_string() == summary.worker_id,
            validation[
                "change_digest"
                if change
                else "summary_digest"
                if agent
                else "report_digest"
            ].as_string()
            == summary.digest,
            validation["session_digest" if agent else "result_digest"].as_string()
            == session.digest,
            session.node_instance_id == summary.node_instance_id,
            session.attempt_id == summary.attempt_id,
            session.run_id == run_id,
            session.worker_id == summary.worker_id,
            session.output_name == ("session" if agent else "result"),
            session.type_name == ("AgentSession" if agent else "CommandResult"),
            session.digest == session.payload_digest,
            session.validation_result == validation,
            session.status == "published",
            session.payload_state == "present",
        )
        .limit(2)
    )
    return len((await connection.execute(statement)).all()) == 1
