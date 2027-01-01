import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select, update

from kora.db.attempt_capacity import AttemptCapacity
from kora.db.connection import Database
from kora.db.identifiers import encode
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_dispatcher,
    node_instance,
    run,
    wait,
)
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.dependency_rules import DependencyOutcome
from kora.engine.dependency_settlement import DependencySettlementState
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.readiness import ReadinessRejected, graph_readiness, prepare_readiness
from kora.ir.deployment_checks import check_authored_document
from kora.ir.document import GraphDocument
from kora.ir.graph_json import ObjectReader
from kora.ir.topology import Graph
from kora.protocols.worker_claim_wire import ClaimWireRejected
from tests.db.closing import ConnectionLedger
from tests.engine.graph_output_cases import child
from tests.engine.join_support import (
    LOCAL,
    MAX_IR,
    join_case,
    join_ir,
    prepared_graph_case,
)
from tests.engine.lock_support import DEADLINE, lock_inventory, wait_for_lock_waiter

EMPTY = AttemptCapacity(0, 0, 0, 0, 0, 0)
ONE = AttemptCapacity(1, 1, 1, 1, 1, 1)
BOTH = AttemptCapacity(2, 2, 2, 2, 1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second"), [("left", "right"), ("right", "left")])
async def test_siblings_share_one_run_and_join_once(
    database: Database, first: str, second: str
) -> None:
    case = await join_case(database)
    assert await case.outcome(database, first) is DependencyOutcome.SATISFIED
    assert await case.outcome(database, second) is DependencyOutcome.SATISFIED
    assert await case.outcome(database) is DependencyOutcome.WAITING
    assert await case.capacity(database) == EMPTY
    first_grant = await case.start(database, first)
    second_grant = await case.start(database, second)
    before = await case.capacity(database)

    early = await case.finish(database, *first_grant)
    partial = await case.outcome(database)
    remaining = await case.capacity(database)
    await database.close()
    reopened = Database(database.settings)
    try:
        case = await case.reload(reopened)
        late = await case.finish(reopened, *second_grant)
        ready = await case.outcome(reopened)
        released = await case.capacity(reopened)
        join = await case.prepare(reopened, "join")
        rival = await case.prepare(reopened, "join")
        async with asyncio.timeout(DEADLINE), asyncio.TaskGroup() as tasks:
            async with reopened.transaction() as writer:
                queued = await case.apply(writer, join)
                follower = tasks.create_task(case.admit(reopened, rival))
                await wait_for_lock_waiter(reopened)
        claim = case.claim(join)
        grant = await claim.claim(reopened)
        assert grant.delivery is not None
        replay = await claim.claim(reopened)
        await case.finish(reopened, claim, grant.delivery)
        final = await case.capacity(reopened)
        saved, nodes, events = await case.promotion.snapshot(reopened)
        async with reopened.read_transaction() as reader:
            outputs = {
                str(row[0]): str(row[1])
                for row in await reader.execute(
                    select(
                        artifact_version.c.node_instance_id, artifact_version.c.id
                    ).where(artifact_version.c.output_name == "summary")
                )
            }
            attempts = (await reader.execute(select(attempt))).mappings().all()
            dispatchers = (
                (await reader.execute(select(attempt_dispatcher))).mappings().all()
            )
    finally:
        await reopened.close()

    assert before == BOTH
    assert remaining == ONE
    assert released == final == EMPTY
    assert early is late is DependencySettlementState.UNCHANGED
    assert partial is DependencyOutcome.WAITING
    assert ready is DependencyOutcome.SATISFIED
    assert queued is AttemptAdmissionState.QUEUED
    assert follower.result() is AttemptAdmissionState.REFUSED
    assert grant.outcome is ClaimOutcome.GRANTED
    assert replay.outcome is ClaimOutcome.REPLAYED
    assert replay.delivery is not None
    assert replay.delivery.encode() == grant.delivery.encode()
    bindings = child(
        ObjectReader(grant.delivery.encode().decode()).object(),
        "claim",
        "input_bindings",
    )
    assert bindings == {
        name: {
            "source": {
                "kind": "artifact",
                "artifact_version_id": outputs[case.ids[path]],
            },
            "path": None,
            "relation": "consumed",
        }
        for name, path in (("first", "left"), ("second", "right"))
    }
    assert saved["status"] == "succeeded"
    assert len(nodes) == len(attempts) == len(dispatchers) == 3
    assert all(
        row["attempt_count"] == 1 and row["run_id"] == saved["id"] for row in nodes
    )
    assert all(
        row["status"] == "succeeded"
        and row["lease_owner"] is None
        and row["outcome"] is not None
        for row in attempts
    )
    assert all(row["closed_at"] is not None for row in dispatchers)
    for kind in ("node.ready", "node.queued", "attempt.claimed", "node.succeeded"):
        assert (
            sum(
                row["kind"] == kind and row["node_instance_id"] == case.ids["join"]
                for row in events
            )
            == 1
        )
    assert reopened.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("slots", "worker_slots"), [(1, 2), (2, 1)])
async def test_ready_sibling_respects_node_and_worker_capacity(
    database: Database, slots: int, worker_slots: int
) -> None:
    case = await join_case(database, slots=slots, worker_slots=worker_slots)
    first = await case.start(database, "left")
    second = await case.prepare(database, "right")
    assert await case.outcome(database, "right") is DependencyOutcome.SATISFIED

    reservation = await case.admit(database, second)
    usage = await case.capacity(database)
    async with database.read_transaction() as reader:
        wait_id = await reader.scalar(select(wait.c.id).where(wait.c.status == "open"))
    claim = case.claim(second)
    if slots == 2:
        assert (await claim.claim(database)).outcome is ClaimOutcome.INELIGIBLE
    await case.finish(database, *first)
    if slots == 1:
        assert isinstance(wait_id, str)
        case.promotion.clock.advance(1)
        assert (
            await case.admit(database, second, wait_id) is AttemptAdmissionState.QUEUED
        )
    issued = await claim.claim(database)
    assert issued.delivery is not None
    await case.finish(database, claim, issued.delivery)
    async with database.read_transaction() as reader:
        active = await reader.scalar(select(wait.c.id).where(wait.c.status == "open"))

    assert reservation is (
        AttemptAdmissionState.WAITING if slots == 1 else AttemptAdmissionState.QUEUED
    )
    assert usage == (ONE if slots == 1 else BOTH)
    assert active is None
    assert issued.outcome is ClaimOutcome.GRANTED
    assert await case.capacity(database) == EMPTY
    assert await case.outcome(database) is DependencyOutcome.SATISFIED


@pytest.mark.asyncio
async def test_one_success_waits_for_the_last_control_parent_before_admission(
    database: Database,
) -> None:
    raw = join_ir("one_success", optional=False, slots=1, routed=False)
    join = child(raw, "graph", "nodes", "join")
    del child(join, "inputs")["second"]
    join["depends_on"] = ["right"]
    case = await prepared_graph_case(database, raw, "left", 1)
    await case.finish(database, *await case.start(database, "left"))
    right = await case.start(database, "right")
    prepared = await case.prepare(database, "join")
    before = await case.promotion.snapshot(database)

    partial = await case.outcome(database)
    early = await case.admit(database, prepared)
    after = await case.promotion.snapshot(database)
    occupied = await case.capacity(database)
    async with database.read_transaction() as reader:
        capacity_wait = await reader.scalar(select(wait.c.id))
    await case.finish(database, *right, failed=True)
    ready = await case.outcome(database)
    admitted = await case.admit(database, prepared)
    repeated = await case.admit(database, prepared)
    _, _, events = await case.promotion.snapshot(database)

    assert partial is DependencyOutcome.WAITING
    assert early is AttemptAdmissionState.REFUSED
    assert before == after
    assert occupied == ONE
    assert capacity_wait is None
    assert ready is DependencyOutcome.SATISFIED
    assert admitted is AttemptAdmissionState.QUEUED
    assert repeated is AttemptAdmissionState.REFUSED
    assert [
        row["kind"] for row in events if row["node_instance_id"] == case.ids["join"]
    ] == ["node.ready", "node.queued"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule", "optional", "reason"),
    [
        ("all_success", True, "trigger_rule_unsatisfied"),
        ("all_done", False, "required_input_unavailable"),
        ("one_success", True, None),
        ("one_failed", True, None),
    ],
)
async def test_join_rechecks_rule_and_required_outputs_after_failure(
    database: Database, rule: str, optional: bool, reason: str | None
) -> None:
    case = await join_case(database, rule, optional=optional)
    right = await case.start(database, "right")
    left = await case.start(database, "left")

    await case.finish(database, *right, failed=True)
    partial = await case.outcome(database)
    settlement = await case.finish(database, *left)
    replay = await case.settle(database)
    if reason is None:
        claim, delivery = await case.start(database, "join")
        await case.finish(database, claim, delivery)
        inputs = child(
            ObjectReader(delivery.encode().decode()).object(), "claim", "input_bindings"
        )
        assert child(inputs, "second", "source") == {"kind": "absent"}
        assert child(inputs, "first", "source")["kind"] == "artifact"
    _, nodes, events = await case.promotion.snapshot(database)

    assert partial is DependencyOutcome.WAITING
    assert replay is DependencySettlementState.UNCHANGED
    assert await case.capacity(database) == EMPTY
    target = next(node for node in nodes if node["node_path"] == "join")
    assert target["attempt_count"] == int(reason is None)
    if reason is None:
        assert settlement is DependencySettlementState.UNCHANGED
        assert target["status"] == "succeeded"
    else:
        assert settlement is DependencySettlementState.SETTLED
        assert target["status"] == "upstream_failed"
        assert [
            event["payload"]
            for event in events
            if event["kind"] == "node.upstream_failed"
        ] == [{"node_path": "join", "reason": reason}]


def test_branch_target_requires_explicit_control_edge_even_with_data_edge() -> None:
    raw = join_ir("one_success", optional=True, slots=None, routed=True)
    left = child(raw, "graph", "nodes", "left")
    del left["depends_on"]
    child(left, "inputs", "source")["from"] = "decide"
    graph = Graph.model_validate(raw["graph"])
    scope = GraphResourceScope(encode(1), encode(2), encode(3))
    pin = GraphVersionPin(scope.graph_id, scope.version_id, "a" * 64)

    with pytest.raises(ReadinessRejected):
        graph_readiness(scope, pin, graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["none_failed_min_one_success", "one_success"])
async def test_selection_guards_only_named_targets_and_join_uses_own_rule(
    database: Database, rule: str
) -> None:
    case = await join_case(database, rule, optional=True, routed=True)
    await case.finish(database, *await case.start(database, "find"))
    async with database.transaction() as writer:
        version = await writer.scalar(
            select(artifact_version.c.id).where(
                artifact_version.c.output_name == "summary"
            )
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == case.ids["decide"])
            .values(
                status="succeeded",
                branch_selection=["left"],
                consumed_versions={"choice": version},
            )
        )
    selected = await case.prepare(database, "left")
    excluded = await case.prepare(database, "right")
    owner = update(node_instance).where(node_instance.c.id == case.ids["decide"])

    refused = await case.admit(database, excluded)
    skipped = await case.settle(database, "right")
    assert await case.admit(database, selected) is AttemptAdmissionState.QUEUED
    selected_claim = case.claim(selected)
    async with database.transaction() as writer:
        await writer.execute(
            owner.values(consumed_versions={"choice": case.ids["find"]})
        )
    stale = await selected_claim.claim(database)
    async with database.transaction() as writer:
        await writer.execute(owner.values(consumed_versions={"choice": version}))
    issued = await selected_claim.claim(database)
    assert issued.delivery is not None
    await case.finish(database, selected_claim, issued.delivery)
    ready = await case.outcome(database)
    claim, delivery = await case.start(database, "join")
    await case.finish(database, claim, delivery)
    saved, nodes, events = await case.promotion.snapshot(database)

    assert stale.outcome is ClaimOutcome.INELIGIBLE
    assert issued.outcome is ClaimOutcome.GRANTED
    assert refused is AttemptAdmissionState.REFUSED
    assert skipped is DependencySettlementState.SETTLED
    assert ready is DependencyOutcome.SATISFIED
    assert saved["status"] == "succeeded"
    assert (
        next(row for row in nodes if row["node_path"] == "right")["attempt_count"] == 0
    )
    assert [row["payload"] for row in events if row["kind"] == "node.skipped"] == [
        {"node_path": "right", "reason": "branch_not_selected"}
    ]
    assert child(
        ObjectReader(delivery.encode().decode()).object(),
        "claim",
        "input_bindings",
        "second",
        "source",
    ) == {"kind": "absent"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["cancelled", "expired", "optional"])
async def test_stale_join_cannot_reserve_capacity(
    database: Database, change: str
) -> None:
    case = await join_case(database, "all_done", optional=change == "optional")
    for path in ("left", "right"):
        await case.finish(database, *await case.start(database, path))
    join = await case.prepare(database, "join")
    async with database.transaction() as writer:
        if change == "cancelled":
            await writer.execute(
                update(run)
                .where(run.c.id == case.promotion.run_id)
                .values(status="cancelled")
            )
        else:
            await writer.execute(
                update(artifact_version)
                .where(
                    artifact_version.c.node_instance_id == case.ids["right"],
                    artifact_version.c.output_name == "summary",
                )
                .values(payload_state="expired")
            )
    before = await case.promotion.snapshot(database)

    stale = await case.admit(database, join)
    if change == "expired":
        with pytest.raises(ClaimWireRejected):
            await case.prepare(database, "join")
    else:
        fresh = await case.prepare(database, "join")
        assert await case.admit(database, fresh) is AttemptAdmissionState.REFUSED
    after = await case.promotion.snapshot(database)

    assert stale is AttemptAdmissionState.REFUSED
    assert after == before
    assert await case.capacity(database) == EMPTY
    assert await lock_inventory(database) == []


@pytest.mark.asyncio
async def test_cancelled_join_transaction_releases_reservation_before_retry(
    database: Database,
) -> None:
    case = await join_case(database)
    for path in ("left", "right"):
        await case.finish(database, *await case.start(database, path))
    original = await case.prepare(database, "join")
    retry = await case.prepare(database, "join")
    before = await case.promotion.snapshot(database)
    ledger = ConnectionLedger(database)
    applied = asyncio.Event()

    async def interrupted() -> None:
        async with database.transaction() as writer:
            assert await case.apply(writer, original) is AttemptAdmissionState.QUEUED
            applied.set()
            await asyncio.Event().wait()

    async with asyncio.timeout(DEADLINE), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(interrupted())
        await applied.wait()
        task.cancel()
    after = await case.promotion.snapshot(database)
    rolled_back = await case.capacity(database)
    retried = await case.admit(database, retry)
    claim = case.claim(retry)
    granted = await claim.claim(database)
    assert granted.delivery is not None
    await case.finish(database, claim, granted.delivery)
    async with database.read_transaction() as reader:
        ids = (
            (
                await reader.execute(
                    select(attempt.c.id).where(
                        attempt.c.node_instance_id == case.ids["join"]
                    )
                )
            )
            .scalars()
            .all()
        )

    assert task.cancelled()
    assert before == after
    assert rolled_back == await case.capacity(database) == EMPTY
    assert retried is AttemptAdmissionState.QUEUED
    assert ids == [retry.binding.attempt_id]
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()
    assert await lock_inventory(database) == []


@pytest.mark.asyncio
async def test_engine_join_does_not_enable_deployment_or_installed_admission(
    database: Database,
) -> None:
    case = await join_case(database, slots=None)
    checked = case.source.checked

    authored = check_authored_document(
        GraphDocument.model_validate_json(checked.canonical_ir)
    )
    with pytest.raises(ReadinessRejected):
        prepare_readiness(checked, max_ir_bytes=MAX_IR)
    for profile in (
        replace(LOCAL, personal=True),
        replace(LOCAL, team_agent=True),
    ):
        with pytest.raises(ClaimWireRejected):
            case.source.prepare(profile)

    assert await case.capacity(database) == EMPTY
    assert [item.code for item in authored.diagnostics.errors] == ["IR028"]


@pytest.mark.asyncio
async def test_concurrent_completions_settle_failed_join_once(
    database: Database,
) -> None:
    case = await join_case(database)
    left = await case.start(database, "left")
    right = await case.start(database, "right")
    ledger = ConnectionLedger(database)

    async with asyncio.timeout(DEADLINE), asyncio.TaskGroup() as tasks:
        success = tasks.create_task(case.finish(database, *left))
        failure = tasks.create_task(case.finish(database, *right, failed=True))
    replay = await case.settle(database)
    _, nodes, events = await case.promotion.snapshot(database)

    assert {success.result(), failure.result()} == {
        DependencySettlementState.UNCHANGED,
        DependencySettlementState.SETTLED,
    }
    assert replay is DependencySettlementState.UNCHANGED
    assert sum(row["kind"] == "node.upstream_failed" for row in events) == 1
    assert {row["node_path"]: row["status"] for row in nodes} == {
        "left": "succeeded",
        "right": "failed",
        "join": "upstream_failed",
    }
    assert await case.capacity(database) == EMPTY
    assert ledger.outstanding == database.units_in_flight() == 0
    assert await lock_inventory(database) == []
