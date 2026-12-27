import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, cast

from pydantic import Field, StrictStr, ValidationError, field_validator
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.completion import complete
from kora.db.connection import Database
from kora.db.identifiers import Clock, IdentifierGenerator, is_identifier
from kora.db.tables import graph_version, trigger_binding
from kora.db.transactions import writer_transaction
from kora.engine.cron import current_operator
from kora.engine.expiry_context import bounded_json
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.locks import TransitionLocks
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    StartAcceptance,
    StartWrite,
    accept_locked_start,
    acquire_manual_start,
    select_manual_start,
)
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_facts import ManualStartFacts, read_manual_start_facts
from kora.engine.start_preparation import StartPreparationLimits
from kora.engine.start_records import (
    AcceptedStart,
    PreparedManualStartRequest,
    StartRecord,
    StartRecordRejected,
    StoredIdentifier,
    prepare_manual_start_request,
)
from kora.engine.start_replay import ReplayOutcome, recheck_locked_manual_start_receipt
from kora.engine.team_execution import TeamExecution
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.parameter_issue import ParameterIssue
from kora.observability import ProcessDiagnostics, SecretAdmissionError
from kora.observability.errors import raise_safe
from kora.protocols.authentication import Principal
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity_records import Identifier
from kora.protocols.loading import ProviderCallFailed, guarded
from kora.protocols.metadata import ProtocolName, ProviderMetadata
from kora.protocols.secret_value import SecretScope, SecretValue
from kora.protocols.trigger import (
    MAX_POLL_EVENTS,
    MAX_WEBHOOK_BYTES,
    Cursor,
    PollBatch,
    PollRequest,
    TriggerAdapter,
    TriggerEvent,
    TriggerMode,
    WebhookRequest,
)


class TriggerRejected(ValueError):
    pass


class TriggerBinding(StartRecord):
    version: Literal[1] = 1
    binding_id: StoredIdentifier
    namespace_id: StoredIdentifier
    graph_id: StoredIdentifier
    graph_version_id: StoredIdentifier
    account_revision: Annotated[int, Field(ge=1)]
    owner: StoredIdentifier
    token_id: StoredIdentifier
    provider: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
    mode: TriggerMode
    senders: tuple[Identifier, ...] = Field(min_length=1, max_length=64, repr=False)
    enabled: bool
    poll_limit: Annotated[int, Field(ge=1, le=MAX_POLL_EVENTS)] = 20
    timeout_seconds: Annotated[float, Field(gt=0, le=60)] = 10.0

    @field_validator("senders", mode="before")
    @classmethod
    def stored_senders(cls, value: object) -> object:
        return tuple(cast("list[object]", value)) if isinstance(value, list) else value


class _State(StartRecord):
    binding: TriggerBinding
    revision: Annotated[int, Field(ge=1, lt=2**31)]
    cursor: Cursor | None = Field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class CustomTriggers:
    database: Database
    team: TeamExecution
    selection: DeploymentSelection
    limits: StartPreparationLimits
    identifiers: IdentifierGenerator
    clock: Clock
    diagnostics: ProcessDiagnostics
    providers: tuple[ProviderMetadata, ...]
    resolve: Callable[[str, SecretScope], SecretValue | None]

    async def _authority(
        self,
        connection: AsyncConnection,
        binding: TriggerBinding,
        *,
        lock: bool,
        managing: bool = False,
    ) -> Principal:
        ns = binding.namespace_id
        if self.team.namespace_id not in (None, ns):
            raise TriggerRejected("binding_invalid")
        operator = await current_operator(
            connection,
            ns,
            binding.owner,
            binding.token_id,
            self.clock,
            team=True,
            lock=lock,
            managing=managing,
        )
        if operator is None:
            raise TriggerRejected("operator_unavailable")
        try:
            revision = await GraphAccounts().require_for_skip(
                connection, ns, binding.graph_id, lock=lock
            )
        except GraphAccountRejected:
            raise TriggerRejected("account_unavailable") from None
        if revision != binding.account_revision:
            raise TriggerRejected("account_unavailable")
        version = graph_version.c
        if not await connection.scalar(
            select(version.id).where(
                version.id == binding.graph_version_id,
                version.graph_id == binding.graph_id,
                version.status == "active",
            )
        ):
            raise TriggerRejected("version_unavailable")
        return operator

    async def bind(self, binding: TriggerBinding) -> None:
        """Register a new installation-approved binding under its operator."""
        binding = TriggerBinding.model_validate(binding)
        async with self.database.transaction() as writer:
            await self._authority(writer, binding, lock=True, managing=True)
            now = self.clock()
            await writer.execute(
                insert(trigger_binding).values(
                    id=binding.binding_id,
                    graph_id=binding.graph_id,
                    kind="custom",
                    spec=binding.model_dump(mode="json"),
                    binding_revision=1,
                    created_at=now,
                    updated_at=now,
                )
            )

    async def _state(
        self, connection: AsyncConnection, binding_id: str, *, lock: bool
    ) -> _State:
        if not is_identifier(binding_id):
            raise TriggerRejected("binding_invalid")
        fields = trigger_binding.c
        statement = select(
            fields.graph_id,
            bounded_json(fields.spec, 65536),
            fields.binding_revision,
            fields.last_fired_key,
        ).where(fields.id == binding_id, fields.kind == "custom")
        if lock:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).one_or_none()
        if row is None:
            raise TriggerRejected("binding_missing")
        try:
            state = _State.model_validate(
                {"binding": row[1], "revision": row[2], "cursor": row[3]}
            )
        except ValidationError:
            raise_safe(TriggerRejected("binding_invalid"))
        binding = state.binding
        if (
            binding.graph_id != row[0]
            or binding.binding_id != binding_id
            or (binding.mode == "webhook" and state.cursor is not None)
        ):
            raise TriggerRejected("binding_invalid")
        if not binding.enabled:
            raise TriggerRejected("binding_disabled")
        return state

    @contextmanager
    def _adapter(
        self, binding: TriggerBinding
    ) -> Generator[tuple[TriggerAdapter, SecretValue], None, None]:
        matches = [
            entry
            for entry in self.providers
            if entry.protocol is ProtocolName.SENSOR and entry.name == binding.provider
        ]
        if len(matches) != 1:
            raise TriggerRejected("provider_unavailable")
        entry = matches[0]
        if entry.config_schema not in (
            {"type": "object", "additionalProperties": False},
            {"type": "object", "properties": {}, "additionalProperties": False},
        ):
            raise TriggerRejected("provider_invalid")
        try:
            adapter = guarded(entry.implementation)
        except ProviderCallFailed:
            raise_safe(TriggerRejected("provider_invalid"))
        if (
            not isinstance(adapter, TriggerAdapter)
            or not callable(adapter.receive)
            or adapter.mode != binding.mode
        ):
            raise TriggerRejected("provider_invalid")
        scope = SecretScope(self.diagnostics)
        try:
            try:
                secret = self.resolve(binding.binding_id, scope)
            except (SecretAdmissionError, OSError, ValueError):
                raise_safe(TriggerRejected("secret_unavailable"))
            if secret is None or not secret.belongs_to(scope) or not secret.reveal():
                raise TriggerRejected("secret_unavailable")
            yield adapter, secret
        finally:
            scope.release()

    async def _ready(self, binding_id: str) -> tuple[_State, Principal]:
        async with self.database.read_snapshot() as reader:
            state = await self._state(reader, binding_id, lock=False)
            principal = await self._authority(reader, state.binding, lock=False)
        return state, principal

    async def preflight(self, binding_id: str) -> None:
        state, _ = await self._ready(binding_id)
        with self._adapter(state.binding):
            return

    async def webhook(self, binding_id: str, request: WebhookRequest) -> str:
        if type(request.body) is not bytes or len(request.body) > MAX_WEBHOOK_BYTES:
            raise TriggerRejected("body_invalid")
        if (
            type(request.signature) is not str
            or not 1 <= len(request.signature) <= 1024
        ):
            raise TriggerRejected("signature_invalid")
        state, principal = await self._ready(binding_id)
        if state.binding.mode != "webhook":
            raise TriggerRejected("mode_invalid")
        deadline = asyncio.get_running_loop().time() + state.binding.timeout_seconds
        async with asyncio.timeout_at(deadline):
            with self._adapter(state.binding) as (adapter, secret):
                try:
                    value = await adapter.receive(request, secret)
                    event = TriggerEvent.model_validate(value)
                except (ValueError, TypeError, OSError, KoraProtocolError):
                    raise_safe(TriggerRejected("delivery_invalid"))
            return await self._deliver(state, principal, event, None, deadline)

    async def poll(self, binding_id: str) -> tuple[str, ...]:
        state, principal = await self._ready(binding_id)
        binding = state.binding
        if binding.mode != "poll":
            raise TriggerRejected("mode_invalid")
        deadline = asyncio.get_running_loop().time() + binding.timeout_seconds
        async with asyncio.timeout_at(deadline):
            request = PollRequest(state.cursor, binding.poll_limit, deadline)
            with self._adapter(binding) as (adapter, secret):
                try:
                    batch = PollBatch.model_validate(
                        await adapter.receive(request, secret)
                    )
                except (ValueError, TypeError, OSError, KoraProtocolError):
                    raise_safe(TriggerRejected("delivery_invalid"))
            if len(batch.items) > binding.poll_limit:
                raise TriggerRejected("poll_limit")
            cursors = {state.cursor}
            for item in batch.items:
                if item.cursor in cursors:
                    raise TriggerRejected("cursor_invalid")
                cursors.add(item.cursor)
            runs: list[str] = []
            for item in batch.items:
                runs.append(
                    await self._deliver(
                        state, principal, item.event, item.cursor, deadline
                    )
                )
                state = _State(
                    binding=binding, revision=state.revision + 1, cursor=item.cursor
                )
            return tuple(runs)

    async def _prepare(
        self,
        principal: Principal,
        request: PreparedManualStartRequest,
        key: str,
        deadline: float,
    ) -> ManualStartFacts | None:
        candidate = await select_manual_start(
            self.database, principal, request, key, deadline=deadline
        )
        if isinstance(candidate, StartAcceptance):
            if candidate.outcome is AcceptanceOutcome.REPLAYED:
                return None
            raise TriggerRejected(candidate.outcome.value)
        selected = await acquire_manual_start(
            self.database, request, candidate, limits=self.limits, deadline=deadline
        )
        if isinstance(selected, StartAcceptance):
            raise TriggerRejected(selected.outcome.value)
        facts = await complete(
            asyncio.to_thread(
                read_manual_start_facts,
                selected,
                request,
                self.selection,
                key=key,
                limits=self.limits,
                team=self.team,
            )
        )
        if isinstance(facts, ParameterIssue):
            raise TriggerRejected("params_invalid")
        if not isinstance(facts, ManualStartFacts):
            raise TriggerRejected("start_unavailable")
        return facts

    async def _deliver(
        self,
        state: _State,
        principal: Principal,
        event: TriggerEvent,
        cursor: str | None,
        deadline: float,
    ) -> str:
        binding = state.binding
        if event.sender not in binding.senders:
            raise TriggerRejected("sender_denied")
        try:
            request = prepare_manual_start_request(
                binding.namespace_id,
                binding.graph_id,
                dict(event.params),
                graph_version_id=binding.graph_version_id,
            )
        except StartRecordRejected:
            raise_safe(TriggerRejected("params_invalid"))
        digest = sha256(event.delivery_key.encode()).hexdigest()
        key = f"trigger: {binding.binding_id}:{digest}"
        facts = await self._prepare(principal, request, key, deadline)
        run_id = self.identifiers.new()
        ns = binding.namespace_id

        def confirm() -> None:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError()
            if self.team.confirmed() is not True:
                raise TriggerRejected("worker_unavailable")

        async with self.database.transaction(admission_deadline=deadline) as writer:
            locks = TransitionLocks(writer)
            await locks.acquire_run(run_id)
            await locks.acquire_scopes(
                manual_start_scopes(ns, binding.graph_id), deadline=deadline
            )
            if await self._state(writer, binding.binding_id, lock=True) != state:
                raise TriggerRejected("binding_changed")
            confirm()
            writer_transaction(writer).before_commit(confirm)
            if not await self.team.available_for(writer, ns, lock=True):
                raise TriggerRejected("worker_unavailable")
            operator = await self._authority(writer, binding, lock=True)
            if facts is None:
                replay = await recheck_locked_manual_start_receipt(
                    writer, locks, operator, request, key, run_id
                )
                if replay.outcome is not ReplayOutcome.MATCHED:
                    raise TriggerRejected("receipt_changed")
                response = replay.response
                if isinstance(response, AcceptedStart):
                    await GraphAccounts().guard_claim(
                        writer, ns, binding.graph_id, response.run_id
                    )
            else:
                result = await accept_locked_start(
                    writer,
                    locks,
                    StartWrite(operator, request, key, facts, run_id, self.clock()),
                    self.identifiers,
                )
                if result.response is None:
                    raise TriggerRejected(result.outcome.value)
                response = result.response
            if not isinstance(response, AcceptedStart) or (
                response.graph_version_id != binding.graph_version_id
            ):
                raise TriggerRejected("start_refused")
            if cursor is not None:
                await writer.execute(
                    update(trigger_binding)
                    .where(trigger_binding.c.id == binding.binding_id)
                    .values(
                        last_fired_key=cursor,
                        binding_revision=state.revision + 1,
                        updated_at=self.clock(),
                    )
                )
            return response.run_id
