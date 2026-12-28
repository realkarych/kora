import asyncio
import hmac
import json
from dataclasses import dataclass, replace

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.run_trigger_limits import START_PREPARATION
from kora.cel_eval.thread import Evaluator
from kora.conformance.authentication import authentication_context, kora_capture
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import run_account, trigger_binding
from kora.db.team_authentication import TeamDirectory
from kora.db.transactions import writer_transaction
from kora.engine.custom_triggers import CustomTriggers, TriggerBinding, TriggerRejected
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.protocols.secret_value import SecretScope, SecretValue
from kora.protocols.trigger import (
    MAX_WEBHOOK_BYTES,
    PollBatch,
    PollItem,
    PollRequest,
    WebhookRequest,
)
from tests.api.deployment_cases import AT, HARNESS, SELECTION, evaluator, skeleton_ir
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import deploy, publish_version, start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.team_authorization.test_team_browser import person
from tests.team_authorization.test_team_clients import grant
from tests.team_authorization.test_team_credentials import bearer
from tests.team_authorization.trigger_adapters import (
    ChatQueue,
    ChatUpdate,
    ProjectHook,
    sensor,
)

__all__ = ["evaluator", "kora_capture"]

KEY = "offline-example-credential-for-triggers"
PROJECT = "project-19"
CHAT = "chat-10:user-5"


def hook(**changes: object) -> WebhookRequest:
    body = json.dumps(
        {
            "issue_id": "issue-171",
            "project_id": PROJECT,
            "severity": "critical",
            "origin": "production",
            **changes,
        }
    ).encode()
    return WebhookRequest(body, hmac.digest(KEY.encode(), body, "sha256").hex())


@dataclass
class Setup:
    engine: CustomTriggers
    binding: TriggerBinding
    queue: ChatQueue

    async def bind_poll(self, limit: int = 2, timeout: float = 10) -> str:
        binding = self.binding.model_copy(
            update={
                "binding_id": self.engine.identifiers.new(),
                "mode": "poll",
                "provider": "chat",
                "senders": (CHAT,),
                "poll_limit": limit,
                "timeout_seconds": timeout,
            }
        )
        await self.engine.bind(binding)
        return binding.binding_id


@pytest_asyncio.fixture
async def setup(
    database: Database,
    evaluator: Evaluator,
    directory: TeamDirectory,
    kora_capture: Capture,
) -> Setup:
    ir = skeleton_ir()
    nodes = child(ir, "graph", "nodes")
    del nodes["approve"], nodes["gate"]
    child(ir, "graph")["params"] = {
        "type": "object",
        "required": ["severity"],
        "properties": {"severity": {"type": "string"}},
        "additionalProperties": False,
    }
    case = await deploy(database, evaluator, ir)
    child(nodes, "agent", "config")["prompt"] = "New default."
    latest = await publish_version(database, evaluator, case, ir)
    assert latest != case.version_id
    owner = await person(database, directory)
    await grant(database, directory, owner, case.namespace_id)
    clock = AuthorityClock(AT)
    credentials = TeamCredentials(database, directory)
    context = replace(authentication_context(kora_capture), clock=clock)
    token = await credentials.issue(owner, "cli", context)
    operator = await credentials.authenticate(bearer(token), context)
    async with database.transaction() as writer:
        revision = await GraphAccounts().set_enabled(
            writer, case.namespace_id, case.graph_id, True, AT
        )
    queue = ChatQueue([], KEY)
    engine = CustomTriggers(
        database,
        TeamExecution(
            HARNESS, "local", "worker", "incarnation", "domain", lambda: True
        ),
        SELECTION,
        START_PREPARATION,
        IdentifierGenerator(clock.now),
        clock.now,
        kora_capture.diagnostics,
        (sensor("issues", ProjectHook()), sensor("chat", queue)),
        lambda _, scope: scope.admit(KEY),
    )
    binding = TriggerBinding(
        binding_id=engine.identifiers.new(),
        namespace_id=case.namespace_id,
        graph_id=case.graph_id,
        graph_version_id=case.version_id,
        account_revision=revision,
        owner=operator.owner,
        token_id=operator.token_id,
        provider="issues",
        mode="webhook",
        senders=(PROJECT,),
        enabled=True,
    )
    await engine.bind(binding)
    return Setup(engine, binding, queue)


@pytest.mark.asyncio
async def test_concurrent_webhooks_replay_pinned_run_per_binding(setup: Setup) -> None:
    engine, binding = setup.engine, setup.binding
    second = engine.identifiers.new()
    await engine.bind(binding.model_copy(update={"binding_id": second}))
    await engine.preflight(binding.binding_id)

    first, replay = await asyncio.gather(
        engine.webhook(binding.binding_id, hook()),
        engine.webhook(binding.binding_id, hook()),
    )
    other = await engine.webhook(second, hook())
    with pytest.raises(TriggerRejected, match="mismatched"):
        await engine.webhook(binding.binding_id, hook(severity="normal"))
    saved = await start_rows(engine.database)
    async with engine.database.read_snapshot() as reader:
        revisions = (await reader.scalars(select(run_account.c.revision))).all()

    assert first == replay != other
    assert len(saved["run"]) == len(saved["receipt"]) == 2
    assert {row["graph_version_id"] for row in saved["run"]} == {
        binding.graph_version_id
    }
    assert revisions == [binding.account_revision] * 2
    assert "issue-171" not in str(saved)
    assert KEY not in str(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delivery", "code"),
    [
        (replace(hook(), signature=""), "signature_invalid"),
        (replace(hook(), body=hook().body + b" "), "delivery_invalid"),
        (hook(project_id="private-project"), "sender_denied"),
        (replace(hook(), body=b"x" * (MAX_WEBHOOK_BYTES + 1)), "body_invalid"),
        (hook(severity=123), "params_invalid"),
        (hook(graph_version="override"), "delivery_invalid"),
        *[
            (hook(origin=source), "delivery_invalid")
            for source in ("evaluation", "judge", "improvement", "graph_output")
        ],
    ],
)
async def test_webhook_refuses_untrusted_delivery(
    setup: Setup, delivery: WebhookRequest, code: str
) -> None:
    engine = setup.engine

    with pytest.raises(TriggerRejected, match=code) as error:
        await engine.webhook(setup.binding.binding_id, delivery)
    saved = await start_rows(engine.database)

    assert str(error.value) == code
    assert not any(saved.values())


@pytest.mark.asyncio
async def test_preflight_requires_enabled_binding_provider_and_secret(
    setup: Setup,
) -> None:
    engine = setup.engine
    key = setup.binding.binding_id
    disabled = engine.identifiers.new()
    await engine.bind(
        setup.binding.model_copy(update={"binding_id": disabled, "enabled": False})
    )
    absent = replace(engine, providers=())
    invalid = replace(
        engine,
        providers=(replace(engine.providers[0], config_schema={"type": "object"}),),
    )
    wrong_mode = replace(engine, providers=(sensor("issues", setup.queue),))

    def unavailable(key: str, scope: SecretScope) -> None:
        return None

    missing_secret = replace(engine, resolve=unavailable)

    with pytest.raises(TriggerRejected, match="provider_unavailable"):
        await absent.preflight(key)
    with pytest.raises(TriggerRejected, match="provider_invalid"):
        await invalid.preflight(key)
    with pytest.raises(TriggerRejected, match="provider_invalid"):
        await wrong_mode.preflight(key)
    with pytest.raises(TriggerRejected, match="secret_unavailable"):
        await missing_secret.preflight(key)
    with pytest.raises(TriggerRejected, match="binding_missing"):
        await engine.preflight(engine.identifiers.new())
    with pytest.raises(TriggerRejected, match="binding_disabled"):
        await engine.webhook(disabled, hook())

    assert not any((await start_rows(engine.database)).values())


@pytest.mark.asyncio
async def test_preflight_refuses_a_released_trigger_secret(setup: Setup) -> None:
    def resolve(binding_id: str, scope: SecretScope) -> SecretValue:
        value = scope.admit(KEY)
        scope.release()
        return value

    engine = replace(setup.engine, resolve=resolve)

    with pytest.raises(TriggerRejected, match="secret_unavailable"):
        await engine.preflight(setup.binding.binding_id)

    assert not any((await start_rows(engine.database)).values())


@pytest.mark.asyncio
async def test_poll_restart_resumes_after_last_commit_and_replays_duplicates(
    setup: Setup,
) -> None:
    engine = setup.engine
    key = await setup.bind_poll()
    setup.queue.updates.extend(
        [ChatUpdate("a"), ChatUpdate("b"), ChatUpdate("a"), ChatUpdate("c")]
    )

    writes = 0

    def interrupt() -> None:
        raise InterruptedError()

    async def registered(connection: AsyncConnection, lock: bool) -> bool:
        nonlocal writes
        if lock:
            writes += 1
            if writes == 2:
                writer_transaction(connection).before_commit(interrupt)
        return True

    team = replace(
        engine.team,
        namespace_id=setup.binding.namespace_id,
        current_registration=registered,
    )

    with pytest.raises(InterruptedError):
        await replace(engine, team=team).poll(key)
    before = await start_rows(engine.database)
    reopened = Database(engine.database.settings)
    try:
        restarted = replace(engine, database=reopened)
        second, duplicate = await restarted.poll(key)
        (last,) = await restarted.poll(key)
        empty = await restarted.poll(key)
    finally:
        await reopened.close()
    after = await start_rows(engine.database)

    assert [request.cursor for request in setup.queue.requests] == [None, "1", "3", "4"]
    assert len(before["run"]) == 1
    assert before["run"][0]["id"] == duplicate
    assert {row["id"] for row in after["run"]} == {second, duplicate, last}
    assert len(after["receipt"]) == 3
    assert empty == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "incoming", [ChatUpdate("a", user_id=4), ChatUpdate("a", chat_id=20)]
)
async def test_foreign_chat_or_user_cannot_advance_poll(
    setup: Setup, incoming: ChatUpdate
) -> None:
    engine = setup.engine
    key = await setup.bind_poll()
    setup.queue.updates.append(incoming)

    with pytest.raises(TriggerRejected, match="sender_denied"):
        await engine.poll(key)
    async with engine.database.read_snapshot() as reader:
        cursor = await reader.scalar(
            select(trigger_binding.c.last_fired_key).where(trigger_binding.c.id == key)
        )

    assert cursor is None
    assert not any((await start_rows(engine.database)).values())


@pytest.mark.asyncio
async def test_revoked_operator_cannot_replay(
    setup: Setup, directory: TeamDirectory
) -> None:
    engine = setup.engine
    key = setup.binding.binding_id
    await engine.webhook(key, hook())
    async with engine.database.transaction() as writer:
        await writer.execute(update(directory.membership).values(operator=False))

    with pytest.raises(TriggerRejected, match="operator_unavailable"):
        await engine.webhook(key, hook())

    assert len((await start_rows(engine.database))["run"]) == 1


@pytest.mark.asyncio
async def test_stale_poll_cannot_rewind_the_committed_cursor(setup: Setup) -> None:
    key = await setup.bind_poll(limit=1)
    setup.queue.updates.extend([ChatUpdate("a"), ChatUpdate("b")])
    entered = asyncio.Event()
    resume = asyncio.Event()

    class DelayedQueue(ChatQueue):
        async def receive(
            self, request: WebhookRequest | PollRequest, secret: SecretValue
        ) -> PollBatch:
            batch = await super().receive(request, secret)
            entered.set()
            await resume.wait()
            return batch

    delayed = DelayedQueue(setup.queue.updates, KEY)
    other = replace(setup.engine, providers=(sensor("chat", delayed),))

    async with asyncio.timeout(15):
        task = asyncio.create_task(other.poll(key))
        await entered.wait()
        await setup.engine.poll(key)
        await setup.engine.poll(key)
        resume.set()
        with pytest.raises(TriggerRejected, match="binding_changed"):
            await task
    empty = await setup.engine.poll(key)

    assert empty == ()
    assert setup.queue.requests[-1].cursor == "2"
    assert len((await start_rows(setup.engine.database))["run"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_poll_deadline_and_cancellation_release_secret(
    setup: Setup, cancel: bool
) -> None:
    key = await setup.bind_poll(timeout=10 if cancel else 0.05)
    entered = asyncio.Event()
    released = asyncio.Event()
    scopes: list[SecretScope] = []

    def resolve(binding_id: str, scope: SecretScope) -> SecretValue:
        scopes.append(scope)
        return scope.admit(KEY)

    class BlockedQueue(ChatQueue):
        async def receive(
            self, request: WebhookRequest | PollRequest, secret: SecretValue
        ) -> PollBatch:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()
            return PollBatch(items=())

    engine = replace(
        setup.engine,
        providers=(sensor("chat", BlockedQueue([], KEY)),),
        resolve=resolve,
    )

    async with asyncio.timeout(15):
        task = asyncio.create_task(engine.poll(key))
        await entered.wait()
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task

    assert released.is_set()
    assert len(scopes) == 1
    assert scopes[0].released
    assert engine.database.units_in_flight() == 0
    assert not any((await start_rows(engine.database)).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["limit", "cursor", "origin"])
async def test_invalid_poll_response_fails_before_start(
    setup: Setup, fault: str
) -> None:
    key = await setup.bind_poll(limit=1 if fault == "limit" else 2)

    class InvalidQueue(ChatQueue):
        async def receive(
            self, request: WebhookRequest | PollRequest, secret: SecretValue
        ) -> PollBatch:
            event = ChatUpdate("b").event()
            if fault == "origin":
                event = event.model_copy(update={"origin": "judge"})
            second = PollItem.model_construct(
                cursor="1" if fault == "cursor" else "2", event=event
            )
            first = PollItem(cursor="1", event=ChatUpdate("a").event())
            return PollBatch.model_construct(items=(first, second))

    engine = replace(setup.engine, providers=(sensor("chat", InvalidQueue([], KEY)),))
    reason = {
        "limit": "poll_limit",
        "cursor": "cursor_invalid",
        "origin": "delivery_invalid",
    }

    with pytest.raises(TriggerRejected, match=reason[fault]):
        await engine.poll(key)

    assert not any((await start_rows(engine.database)).values())


@pytest.mark.asyncio
async def test_account_revision_change_invalidates_binding(setup: Setup) -> None:
    binding = setup.binding
    engine = setup.engine
    async with engine.database.transaction() as writer:
        await GraphAccounts().set_enabled(
            writer, binding.namespace_id, binding.graph_id, True, AT
        )

    with pytest.raises(TriggerRejected, match="account_unavailable"):
        await engine.webhook(binding.binding_id, hook())

    assert not any((await start_rows(engine.database)).values())
