from dataclasses import dataclass
from enum import Enum, auto

from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.graph_defaults import default_number, save_graph_default
from kora.db.protection import GraphProtected, guard_default
from kora.db.tables import api_token, graph, graph_version, graph_version_read_admission
from kora.db.team_authentication import TeamDirectory
from kora.db.tokens import REVOKED
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import GraphVersionDigests
from kora.engine.locks import Scope, ScopeKind, TransitionLocks
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock


class DefaultChangeRefusal(Enum):
    FORBIDDEN = auto()
    MISSING = auto()
    CONFLICT = auto()


@dataclass(frozen=True, slots=True)
class GraphDefaultChange:
    scope: GraphResourceScope
    name: str
    number: int
    digests: GraphVersionDigests
    expected: str

    async def authorized(
        self, writer: AsyncConnection, principal: Principal, clock: Clock, *, team: bool
    ) -> bool:
        namespace_id = self.scope.namespace_id
        if team:
            return await TeamDirectory().permits_mutation(
                writer,
                principal.owner,
                principal.token_id,
                namespace_id,
                "editor",
                clock.now,
                lock=True,
            )
        token = api_token.c
        with await writer.execute(
            select(token.namespaces, token.expires_at)
            .where(
                token.id == principal.token_id,
                token.owner == principal.owner,
                token.kind == "user",
            )
            .with_for_update(read=True)
        ) as result:
            row = result.one_or_none()
        if row is None:
            return False
        grants, expires = row
        if expires is not None and (expires == REVOKED or clock.now() >= expires):
            return False
        current = Principal.model_validate(
            principal.model_dump() | {"namespaces": grants}
        )
        return permits(current, namespace_id, NamespaceOperation.PUBLISH)

    async def apply(
        self,
        writer: AsyncConnection,
        principal: Principal,
        clock: Clock,
        *,
        team: bool,
        deadline: float,
    ) -> DefaultChangeRefusal | None:
        namespace_id, graph_id = self.scope.namespace_id, self.scope.graph_id
        target, digests = self.scope.version_id, self.digests
        await TransitionLocks(writer).acquire_scopes(
            (
                Scope(ScopeKind.NAMESPACE, (namespace_id,)),
                Scope(ScopeKind.GRAPH, (graph_id,)),
            ),
            deadline=deadline,
        )
        version = graph_version.c
        eligible = await writer.scalar(
            select(version.id)
            .join(graph, graph.c.id == version.graph_id)
            .join(
                graph_version_read_admission,
                graph_version_read_admission.c.graph_version_id == version.id,
            )
            .where(
                graph.c.namespace_id == namespace_id,
                graph.c.id == graph_id,
                graph.c.name == self.name,
                version.id == target,
                version.number == self.number,
                version.status == "active",
                version.value_encoding_version == 1,
                graph_version_read_admission.c.format_version == 1,
                version.ir_digest == digests.ir_digest,
                version.execution_contract_digest == digests.execution_contract_digest,
                version.deployment_digest == digests.deployment_digest,
            )
            .with_for_update(read=True)
        )
        if not await self.authorized(writer, principal, clock, team=team):
            return DefaultChangeRefusal.FORBIDDEN
        if eligible is None:
            return DefaultChangeRefusal.MISSING
        matches = await writer.scalar(
            select(version.id).where(
                version.graph_id == graph_id,
                version.id == self.expected,
                version.number == default_number(literal(graph_id)),
            )
        )
        if matches is None:
            return DefaultChangeRefusal.CONFLICT
        try:
            if target != self.expected:
                await save_graph_default(writer, graph_id, self.number, clock.now())
            else:
                await guard_default(writer, graph_id)
        except GraphProtected:
            return DefaultChangeRefusal.FORBIDDEN
        return None
