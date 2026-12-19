from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text
from kora.db.dependency_reads import selected_target
from kora.db.identifiers import IDENTIFIER_LENGTH, is_identifier
from kora.db.tables import artifact_version, attempt, node_instance
from kora.db.types import DIGEST_LENGTH
from kora.engine.readiness import PreparedReadiness, ReadinessNode
from kora.protocols.worker_claim_wire import ClaimWireRejected


@dataclass(frozen=True, slots=True)
class PublishedInput:
    producer: str
    producer_kind: str
    output: str
    type_name: str
    version_id: str
    contract_digest: str


async def published_input(
    connection: AsyncConnection,
    run_id: str,
    producer: str,
    producer_kind: str,
    output: str,
    type_name: str,
) -> PublishedInput | None:
    node, active, artifact = node_instance.c, attempt.c, artifact_version.c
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
            node.node_path == producer,
            node.kind == producer_kind,
            node.top_level.is_(True),
            node.subgraph_attempt == 1,
            node.status == "succeeded",
            active.status == "succeeded",
            artifact.output_name == output,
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
    return PublishedInput(producer, producer_kind, output, type_name, version, digest)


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


async def inputs_current(
    connection: AsyncConnection,
    run_id: str,
    inputs: tuple[PublishedInput, ...],
    gate: BranchGate | None = None,
) -> bool:
    if gate is not None and (
        len(inputs) != 1
        or await selected_target(
            connection,
            run_id,
            gate.owner,
            (gate.target,),
            consumed={gate.input_name: inputs[0].version_id},
        )
        != gate.target
    ):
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
            )
            != item
        ):
            return False
    return True
