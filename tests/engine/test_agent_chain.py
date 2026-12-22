from dataclasses import replace

import pytest
from sqlalchemy import select, update

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database
from kora.db.tables import artifact_version, node_instance
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.dependency_rules import DependencyOutcome
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from tests.engine.graph_output_cases import child
from tests.engine.join_support import LOCAL, JoinCase, join_ir, prepared_graph_case

PERSONAL = replace(LOCAL, personal_codex=True)


async def chain(database: Database) -> JoinCase:
    raw = join_ir("all_success", optional=False, slots=None, routed=False)
    nodes = child(raw, "graph", "nodes")
    nodes.pop("join")
    nodes["join"] = nodes.pop("right")
    child(nodes, "join", "inputs")["draft"] = {
        "type": "StructuredOutput",
        "from": "left",
        "output": "summary",
    }
    case = await prepared_graph_case(database, raw, "left", 1)
    assert await case.outcome(database) is DependencyOutcome.WAITING
    root = await case.prepare(database, "left", installation=PERSONAL)
    assert await case.admit(database, root) == AttemptAdmissionState.QUEUED
    claim = case.claim(root)
    grant = await claim.claim(database)
    assert grant.delivery is not None
    await case.finish(database, claim, grant.delivery)
    async with database.transaction() as writer:
        validation = await writer.scalar(
            select(artifact_version.c.validation_result).where(
                artifact_version.c.attempt_id == root.binding.attempt_id,
                artifact_version.c.output_name == "summary",
            )
        )
        assert isinstance(validation, dict)
        checked: JsonObject = {
            **validation,
            "execution_contract_digest": case.promotion.pin.execution_contract_digest,
        }
        await writer.execute(
            update(artifact_version)
            .where(artifact_version.c.attempt_id == root.binding.attempt_id)
            .values(validation_result=checked)
        )
    return case


@pytest.mark.asyncio
async def test_chain_admission_claim_and_replay_recheck_the_saved_publication(
    database: Database,
) -> None:
    case = await chain(database)
    assert await case.outcome(database) is DependencyOutcome.SATISFIED
    prepared = await case.prepare(database, "join", installation=PERSONAL)
    (published,) = prepared.published_inputs
    version = published.version_id
    summary = update(artifact_version).where(artifact_version.c.id == version)
    async with database.transaction() as writer:
        await writer.execute(summary.values(payload_digest="c" * 64))

    refused = await case.admit(database, prepared)
    async with database.transaction() as writer:
        await writer.execute(summary.values(payload_digest="a" * 64))
    queued = await case.admit(database, prepared)
    claim = case.claim(prepared)
    async with database.transaction() as writer:
        await writer.execute(summary.values(digest="c" * 64, payload_digest="c" * 64))
    invalid = await claim.claim(database)
    async with database.transaction() as writer:
        await writer.execute(summary.values(digest="a" * 64, payload_digest="a" * 64))
    grant = await claim.claim(database)
    replay = await claim.replay(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == case.ids["join"])
            .values(consumed_versions={})
        )
    with pytest.raises(ClaimSourcesRejected):
        await claim.replay(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == case.ids["join"])
            .values(consumed_versions={"draft": version})
        )
        await writer.execute(summary.values(payload_state="missing"))
    with pytest.raises(ClaimSourcesRejected):
        await claim.replay(database)

    async with database.transaction() as writer:
        await writer.execute(summary.values(payload_state="present"))
        original = await writer.scalar(
            select(artifact_version.c.validation_result).where(
                artifact_version.c.id == version
            )
        )
    assert isinstance(original, dict)
    producer_pair = update(artifact_version).where(
        artifact_version.c.run_id == case.promotion.run_id
    )
    for field, replacement in (
        ("attempt_id", prepared.binding.attempt_id),
        ("execution_contract_digest", "e" * 64),
    ):
        async with database.transaction() as writer:
            await writer.execute(
                producer_pair.values(validation_result={**original, field: replacement})
            )
        with pytest.raises(ClaimSourcesRejected):
            await claim.replay(database)
    async with database.transaction() as writer:
        await writer.execute(producer_pair.values(validation_result=original))
    assert grant.delivery is not None
    await case.finish(database, claim, grant.delivery)

    assert refused is AttemptAdmissionState.REFUSED
    assert queued is AttemptAdmissionState.QUEUED
    assert invalid.outcome is ClaimOutcome.INELIGIBLE
    assert grant.outcome is ClaimOutcome.GRANTED
    assert replay.outcome is ClaimOutcome.REPLAYED
    assert replay.delivery is not None
    assert replay.delivery.encode() == grant.delivery.encode()
    bindings = child(
        ObjectReader(grant.delivery.encode().decode()).object(),
        "claim",
        "input_bindings",
    )
    assert child(bindings, "draft", "source") == {
        "kind": "artifact",
        "artifact_version_id": version,
    }
    assert child(bindings, "data") == {
        "source": "run_parameter",
        "run_id": case.promotion.run_id,
        "path": [],
    }
