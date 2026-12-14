import asyncio
import gc
import sys
from types import FrameType
from typing import cast

import pytest
from sqlalchemy import Row, event
from sqlalchemy.util import await_

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_trigger_route import manual_start_preparation
from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.graph_resource_owner_reads import acquire_graph_resource_owners
from kora.engine.start_acceptance import StartCandidate, select_manual_start
from kora.engine.start_facts import SelectedStartVersion
from tests.api.deployment_cases import HARNESS, evaluator, preparer
from tests.api.support import deployment_services
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.engine.start_cases import KEY, deploy, request_for, start_read_deadline

__all__ = ["evaluator", "preparer"]


@pytest.mark.asyncio
async def test_trigger_acquisition_exit_releases_snapshot_with_retained_cancellation(
    database: Database, evaluator: Evaluator, preparer: DeploymentPreparer
) -> None:
    case = await deploy(database, evaluator)
    request = request_for(case)
    deadline = start_read_deadline()
    candidate = await select_manual_start(
        database, case.user, request, KEY, deadline=deadline
    )
    assert isinstance(candidate, StartCandidate)
    selected_ids: list[int] = []
    cancelled = False
    ledger = ConnectionLedger(database)

    def observe(frame: FrameType, event: str, value: object) -> None:
        nonlocal cancelled
        if (
            event == "return"
            and frame.f_code.co_name == "_acquire"
            and frame.f_globals.get("__name__") == "kora.engine.start_acceptance"
            and isinstance(value, SelectedStartVersion)
        ):
            selected_ids.append(id(value))
        if (
            selected_ids
            and not cancelled
            and event == "call"
            and frame.f_code.co_name == "read_snapshot"
            and frame.f_globals.get("__name__") == "kora.db.connection"
        ):
            task = asyncio.current_task()
            assert task is not None
            cancelled = True
            task.cancel()

    incumbent = sys.getprofile()
    prepare = manual_start_preparation(
        deployment_services(database, preparer, HARNESS), request, KEY
    )

    sys.setprofile(observe)
    try:
        caller = asyncio.ensure_future(prepare(candidate, deadline))
        with pytest.raises(asyncio.CancelledError) as failure:
            await caller
    finally:
        sys.setprofile(incumbent)
    async with preparer.hold():
        released = not any(
            type(value) is SelectedStartVersion and id(value) in selected_ids
            for value in gc.get_objects()
        )

    assert cancelled
    assert selected_ids
    assert failure.value.__traceback__ is not None
    assert released
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_trigger_cancellation_during_owner_read_discards_native_graph_row(
    database: Database, evaluator: Evaluator, preparer: DeploymentPreparer
) -> None:
    case = await deploy(database, evaluator)
    request = request_for(case)
    deadline = start_read_deadline()
    candidate = await select_manual_start(
        database, case.user, request, KEY, deadline=deadline
    )
    assert isinstance(candidate, StartCandidate)
    prepare = manual_start_preparation(
        deployment_services(database, preparer, HARNESS), request, KEY
    )
    owner_entered, finish_owner = asyncio.Event(), asyncio.Event()
    row_ids: list[int] = []
    ledger = ConnectionLedger(database)
    engine = database.reader_engine.sync_engine

    def observe_row(frame: FrameType, profile_event: str, _: object) -> None:
        if (
            profile_event == "call"
            and frame.f_code is acquire_graph_resource_owners.__code__
            and not row_ids
        ):
            parent = frame.f_back
            assert parent is not None
            row = parent.f_locals["row"]
            assert isinstance(row, Row)
            assert gc.is_tracked(row)
            row_ids.append(id(cast(object, row)))

    def pause_owner(_: object, cursor: object, statement: str, *args: object) -> None:
        if "graph_version_resource_owner" in statement:
            owner_entered.set()
            await_(finish_owner.wait())

    event.listen(engine, "before_cursor_execute", pause_owner)
    original_profile = sys.getprofile()
    sys.setprofile(observe_row)
    caller = asyncio.ensure_future(prepare(candidate, deadline))
    try:
        await asyncio.wait_for(owner_entered.wait(), CONDITION_DEADLINE_SECONDS)
        assert row_ids
        assert ledger.outstanding == database.units_in_flight() == 1
        caller.cancel("cancel during trigger owner read")
        with pytest.raises(asyncio.CancelledError) as failure:
            await asyncio.wait_for(caller, CONDITION_DEADLINE_SECONDS)
    finally:
        finish_owner.set()
        if not caller.done():
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        sys.setprofile(original_profile)
        event.remove(engine, "before_cursor_execute", pause_owner)

    async with preparer.hold():
        retained_row = any(
            isinstance(value, Row) and id(cast(object, value)) in row_ids
            for value in gc.get_objects()
        )

    assert failure.value.args == ("cancel during trigger owner read",)
    assert failure.value.__cause__ is failure.value.__context__ is None
    assert not retained_row
    assert ledger.outstanding == database.units_in_flight() == 0
