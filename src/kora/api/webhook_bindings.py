from dataclasses import dataclass
from typing import Literal

from pydantic import StrictBool
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import Clock, IdentifierGenerator
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.cron import current_operator, require_profile
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.locks import TransitionLocks
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_records import StoredIdentifier
from kora.engine.team_execution import TeamExecution
from kora.engine.webhook_bindings import save_webhook, webhook_row
from kora.models.errors import WireRecord
from kora.models.webhooks import (
    WebhookCommand,
    WebhookResponse,
    WebhookTarget,
    WebhookView,
)
from kora.protocols.authentication import Principal
from kora.protocols.identity import Identifier


class WebhookSpec(WireRecord):
    version: Literal[1]
    namespace_id: StoredIdentifier
    graph_id: StoredIdentifier
    owner: Identifier
    token_id: Identifier
    team: StrictBool
    view: WebhookView


@dataclass(frozen=True)
class Binding:
    spec: WebhookSpec
    revision: int

    def response(self) -> WebhookResponse:
        return WebhookResponse(items=(self.spec.view,))


async def read_binding(
    reader: AsyncConnection, command: WebhookTarget, *, team: bool
) -> Binding | None:
    row = await webhook_row(
        reader, command.namespace, command.graph, command.trigger_name
    )
    if row is None:
        return None
    binding_id, graph_id, namespace_id, revision, document = row
    spec = WebhookSpec.model_validate(document)
    if (
        spec.namespace_id != namespace_id
        or spec.graph_id != graph_id
        or spec.view.binding_id != binding_id
        or spec.view.name != command.trigger_name
        or spec.team != team
        or type(revision) is not int
        or revision < 1
    ):
        raise ValueError("Invalid webhook binding.")
    return Binding(spec, revision)


@dataclass(frozen=True)
class WebhookChange:
    command: WebhookCommand
    principal: Principal
    namespace_id: str
    graph_id: str
    team: bool
    profile: TeamExecution | None
    clock: Clock
    identifiers: IdentifierGenerator

    async def apply(
        self, writer: AsyncConnection, deadline: float
    ) -> WebhookResponse | None:
        ns, graph_id = self.namespace_id, self.graph_id
        action, profile = self.command.action, self.profile
        await TransitionLocks(writer).acquire_scopes(
            manual_start_scopes(ns, graph_id), deadline=deadline
        )
        if (
            self.team
            and action != "pause"
            and (
                profile is None
                or not await profile.available_for(writer, ns, lock=True)
            )
        ):
            raise GraphAccountRejected()
        operator = await current_operator(
            writer,
            ns,
            self.principal.owner,
            self.principal.token_id,
            self.clock,
            team=self.team,
            lock=True,
            managing=True,
        )
        if operator is None:
            raise GraphAccountRejected()
        if profile is not None and action != "pause":
            await require_profile(writer, profile, ns, graph_id)
        current = await read_binding(writer, self.command, team=self.team)
        if current is None and action != "set":
            return None
        if current is not None and (
            current.spec.namespace_id != ns or current.spec.graph_id != graph_id
        ):
            raise GraphAccountRejected()
        view = WebhookView(
            name=self.command.trigger_name,
            binding_id=current.spec.view.binding_id
            if current
            else self.identifiers.new(),
            paused=current.spec.view.paused
            if current and action == "set"
            else action == "pause",
        )
        spec = WebhookSpec(
            version=1,
            namespace_id=ns,
            graph_id=graph_id,
            owner=operator.owner
            if action == "set" or not current
            else current.spec.owner,
            token_id=operator.token_id
            if action == "set" or not current
            else current.spec.token_id,
            team=self.team,
            view=view,
        )
        if not current or current.spec != spec:
            await save_webhook(
                writer,
                view.binding_id,
                graph_id,
                view.name,
                spec.model_dump(mode="json"),
                current.revision + 1 if current else 1,
                self.clock(),
            )
        visible = permits(self.principal, ns, NamespaceOperation.READ) and permits(
            operator, ns, NamespaceOperation.READ
        )
        return WebhookResponse(items=(view,) if visible else ())
