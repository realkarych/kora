import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio
from sqlalchemy import event, select

from kora.cel_eval.thread import Evaluator
from kora.conformance.authentication import authentication_context, kora_capture
from kora.conformance.capture import Capture
from kora.db.connection import POSTGRESQL_WAL_SETTINGS_QUERY, Database, Dialect
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import run_account
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    BrowserStart,
    StartAcceptance,
)
from kora.engine.start_facts import ManualStartFacts
from kora.engine.team_execution import TeamExecution
from kora.plugins.authentication.team_credentials import TeamCredentials
from tests.api.deployment_cases import AT, HARNESS, evaluator, skeleton_ir
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import (
    DeployedGraph,
    commit,
    deploy,
    facts_for,
    request_for,
    start_rows,
)
from tests.plugins.authentication.support import AuthorityClock
from tests.team_authorization.test_team_browser import person
from tests.team_authorization.test_team_clients import grant
from tests.team_authorization.test_team_credentials import bearer

__all__ = ["evaluator", "kora_capture"]

PROFILE = TeamExecution(
    HARNESS, "local", "worker", "incarnation", "domain", lambda: True
)
REFUSED = StartAcceptance(AcceptanceOutcome.REFUSED)


@pytest_asyncio.fixture
async def deployed(
    database: Database,
    evaluator: Evaluator,
    accounts: GraphAccounts,
    directory: TeamDirectory,
    kora_capture: Capture,
) -> DeployedGraph:
    ir = skeleton_ir()
    child(ir, "graph")["overlap"] = "skip"
    nodes = child(ir, "graph", "nodes")
    del nodes["approve"], nodes["gate"]
    case = await deploy(database, evaluator, ir)
    owner = await person(database, directory)
    await grant(database, directory, owner, case.namespace_id)
    provider = TeamCredentials(database, directory)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock(AT))
    token = await provider.issue(owner, "cli", ctx)
    operator = await provider.authenticate(bearer(token), ctx)
    async with database.transaction() as writer:
        await accounts.set_enabled(writer, case.namespace_id, case.graph_id, True, AT)
    return replace(case, user=operator)


@pytest.mark.asyncio
async def test_overlap_skip_requires_current_account_for_write_and_both_replays(
    database: Database, deployed: DeployedGraph, accounts: GraphAccounts
) -> None:
    case = deployed
    request = request_for(case, version=case.version_id)
    first = await facts_for(database, case, request, team=PROFILE)
    assert isinstance(first, ManualStartFacts)
    accepted = await commit(database, case, request, first)
    assert accepted.outcome is AcceptanceOutcome.ACCEPTED
    skip = await facts_for(database, case, request, "skip", team=PROFILE)
    assert isinstance(skip, ManualStartFacts)
    saved = await commit(database, case, request, skip, "skip")
    assert saved.outcome is AcceptanceOutcome.SKIPPED
    fresh = await facts_for(database, case, request, "new", team=PROFILE)
    assert isinstance(fresh, ManualStartFacts)
    before = await start_rows(database)

    async with database.transaction() as writer:
        await accounts.set_enabled(writer, case.namespace_id, case.graph_id, False, AT)
    refused = [
        await commit(database, case, request, fresh, "new"),
        await facts_for(database, case, request, "skip", team=PROFILE),
        await commit(database, case, request, skip, "skip"),
    ]
    async with database.transaction() as writer:
        await accounts.set_enabled(writer, case.namespace_id, case.graph_id, True, AT)
    restored = await facts_for(database, case, request, "skip", team=PROFILE)
    old_run = await facts_for(database, case, request, team=PROFILE)
    after = await start_rows(database)
    async with database.read_transaction() as reader:
        revisions = (await reader.scalars(select(run_account.c.revision))).all()

    assert refused == [REFUSED] * 3
    assert restored == StartAcceptance(AcceptanceOutcome.REPLAYED, saved.response)
    assert old_run == REFUSED
    assert after == before
    assert revisions == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True], ids=["worker", "browser"])
async def test_profile_loss_before_native_commit_rolls_back_a_new_start(
    database: Database, deployed: DeployedGraph, direct: bool
) -> None:
    case = deployed
    request = request_for(case, version=case.version_id)
    active = asyncio.Event()
    active.set()
    recorded = asyncio.Event()
    postgres = database.dialect is Dialect.POSTGRESQL

    def confirmed() -> bool:
        if recorded.is_set() and not postgres:
            asyncio.get_running_loop().call_soon(active.clear)
        return active.is_set()

    browser = None
    if direct:
        session_id = IdentifierGenerator(AuthorityClock(AT).now).new()
        browser = BrowserStart(case.user.owner, session_id, confirmed)
        case = replace(case, user=case.user.model_copy(update={"token_id": session_id}))
    profile = PROFILE if direct else replace(PROFILE, confirmed=confirmed)
    facts = await facts_for(database, case, request, team=profile)
    assert isinstance(facts, ManualStartFacts)
    before = await start_rows(database)
    guarded = Database(database.settings, require_postgresql_wal_settings=postgres)

    def revoke(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.startswith("INSERT INTO event "):
            recorded.set()
        if recorded.is_set() and statement == POSTGRESQL_WAL_SETTINGS_QUERY.text:
            active.clear()

    event.listen(guarded.writer_engine.sync_engine, "after_cursor_execute", revoke)
    try:
        result = await commit(guarded, case, request, facts, browser=browser)
    finally:
        await guarded.close()
    after = await start_rows(database)
    async with database.read_transaction() as reader:
        binding = await reader.scalar(select(run_account.c.run_id))

    assert recorded.is_set()
    assert not active.is_set()
    assert result == REFUSED
    assert after == before
    assert binding is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["write", "read", "locked_replay", "release"])
async def test_profile_loss_during_acceptance_withholds_receipt_and_rolls_back(
    database: Database, deployed: DeployedGraph, stage: str
) -> None:
    case = deployed
    request = request_for(case, version=case.version_id)
    active = asyncio.Event()
    active.set()
    profile = replace(PROFILE, confirmed=active.is_set)
    facts = await facts_for(database, case, request, team=profile)
    assert isinstance(facts, ManualStartFacts)
    if stage != "write":
        accepted = await commit(database, case, request, facts)
        assert accepted.outcome is AcceptanceOutcome.ACCEPTED
    before = await start_rows(database)
    engine = database.reader_engine if stage == "read" else database.writer_engine
    marker = "INSERT INTO event " if stage == "write" else "FROM graph_account_revision"

    def revoke(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if marker in statement:
            active.clear()

    def released(*args: object) -> None:
        active.clear()

    hook = "checkin" if stage == "release" else "after_cursor_execute"
    callback = released if stage == "release" else revoke
    event.listen(engine.sync_engine, hook, callback)
    try:
        if stage == "read":
            result = await facts_for(database, case, request, team=profile)
        else:
            result = await commit(database, case, request, facts)
    finally:
        event.remove(engine.sync_engine, hook, callback)
    after = await start_rows(database)
    async with database.read_transaction() as reader:
        bindings = (await reader.scalars(select(run_account.c.run_id))).all()

    assert not active.is_set()
    assert result == REFUSED
    assert after == before
    assert bindings == [row["id"] for row in before["run"]]
