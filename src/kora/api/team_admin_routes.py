import asyncio
import json
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from kora.api.errors import definitive_error, request_rejection
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import (
    BodyRejected,
    authorized_namespace,
    read_json_body,
)
from kora.api.responses import error_response
from kora.api.routes import ROUTE_METHODS, RouteName
from kora.db.connection import (
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.graph_catalog import GRAPH_NAME
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.tables import (
    event,
    graph_account_revision,
    namespace,
    team_identity,
    team_membership,
)
from kora.db.team_authentication import (
    MAX_MEMBERSHIPS,
    TeamAuthorityInvalid,
    TeamDirectory,
)
from kora.db.types import normalise_timestamp
from kora.engine.authorization import NamespaceOperation
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import finite_float, refuse_constant, unique_object
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.team_admin import (
    GraphAccountState,
    GraphAccountUpdate,
    IdentityAllowlistEntry,
    IdentityCreate,
    IdentityRecord,
    IdentityUpdate,
    MemberList,
    MemberRecord,
    MembershipFlags,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock

INSTANCE_ADMIN_ENV: Final = "KORA_TEAM_INSTANCE_ADMIN"
MAX_INSTANCE_ADMINS: Final = 100
MAX_ALLOWLIST_BYTES: Final = 64 * 1024
MAX_ADMIN_BODY_BYTES: Final = 4096
NO_STORE: Final[dict[str, str]] = {"Cache-Control": "no-store"}

ADMIN_COMPONENT: Final = CATALOG.register_component("admin.team")
ADMIN_OUTCOME: Final = CATALOG.register(
    EventSpec(
        "admin.team.outcome",
        ADMIN_COMPONENT,
        Level.INFO,
        "a team admin operation finished",
        {"operation": FieldKind.STRING, "outcome": FieldKind.STRING},
    )
)

_ALLOWLIST_ADAPTER: TypeAdapter[tuple[IdentityAllowlistEntry, ...]] = TypeAdapter(
    tuple[IdentityAllowlistEntry, ...]
)


def parse_instance_admins(raw: str | None) -> frozenset[tuple[str, str]]:
    """Parse KORA_TEAM_INSTANCE_ADMIN JSON allowlist into (issuer, subject) pairs."""
    if raw is None or raw == "":
        return frozenset()
    encoded = raw.encode("utf-8")
    if len(encoded) > MAX_ALLOWLIST_BYTES:
        raise ValueError("Invalid instance admin configuration.")
    try:
        parsed: object = json.loads(
            raw,
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
            parse_float=finite_float,
        )
        entries = _ALLOWLIST_ADAPTER.validate_python(parsed)
    except (ValueError, RecursionError, ValidationError):
        raise ValueError("Invalid instance admin configuration.") from None
    if len(entries) > MAX_INSTANCE_ADMINS:
        raise ValueError("Invalid instance admin configuration.")
    return frozenset((entry.issuer, entry.subject) for entry in entries)


def _json(payload: JsonObject | dict[str, object], status: int = 200) -> Response:
    return JSONResponse(payload, status_code=status, headers=NO_STORE)


def _empty(status: int = 204) -> Response:
    return Response(status_code=status, headers=NO_STORE)


def _error(code: ApiErrorCode, method: str) -> Response:
    response = error_response(
        definitive_error(code, request_id=current_exchange().request_id),
        method=method,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _actor(principal: Principal) -> JsonObject:
    return {
        "kind": "user",
        "owner": principal.owner,
        "token_id": principal.token_id,
    }


def _record_outcome(operation: str, outcome: str) -> None:
    current_exchange().logger.emit(ADMIN_OUTCOME, operation=operation, outcome=outcome)


async def _require_empty_body(request: Request) -> bool:
    async for chunk in request.stream():
        if chunk:
            return False
    return True


async def _insert_audit_event(
    writer: AsyncConnection,
    identifiers: IdentifierGenerator,
    namespace_id: str,
    kind: str,
    actor: JsonObject,
    payload: JsonObject,
    now: datetime,
) -> None:
    await writer.execute(
        insert(event).values(
            id=identifiers.new(),
            namespace_id=namespace_id,
            run_id=None,
            node_instance_id=None,
            attempt_id=None,
            kind=kind,
            actor=actor,
            payload=payload,
            at=now,
            created_at=now,
            updated_at=now,
        )
    )


async def _lock_identities(
    writer: AsyncConnection, owner_ids: tuple[str, ...]
) -> dict[str, bool]:
    ordered = sorted(set(owner_ids))
    if not ordered:
        return {}
    rows = (
        await writer.execute(
            select(team_identity.c.id, team_identity.c.enabled)
            .where(team_identity.c.id.in_(ordered))
            .order_by(team_identity.c.id)
            .with_for_update()
        )
    ).all()
    return {str(row[0]): bool(row[1]) for row in rows}


async def _has_other_enabled_admin(
    writer: AsyncConnection, namespace_id: str, excluded_owner_id: str
) -> bool:
    person, grant = team_identity.c, team_membership.c
    other = await writer.scalar(
        select(grant.owner_id)
        .select_from(team_membership.join(team_identity, grant.owner_id == person.id))
        .where(
            grant.namespace_id == namespace_id,
            grant.admin.is_(True),
            person.enabled.is_(True),
            grant.owner_id != excluded_owner_id,
        )
        .order_by(grant.owner_id)
        .limit(1)
        .with_for_update(read=True, of=team_identity)
    )
    return other is not None


def _valid_graph_name(value: str) -> bool:
    try:
        GRAPH_NAME.validate_python(value)
    except ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class TeamAdminRoutes:
    database: Database
    clock: Clock
    identifiers: IdentifierGenerator
    instance_admins: frozenset[tuple[str, str]]
    directory: TeamDirectory = TeamDirectory()
    accounts: GraphAccounts = GraphAccounts()
    max_memberships: int = MAX_MEMBERSHIPS

    def register(self, app: FastAPI) -> None:
        errors: dict[int | str, dict[str, object]] = {
            status: {"model": ApiErrorEnvelope}
            for status in (401, 403, 404, 409, 422, 500, 503)
        }
        app.add_api_route(
            RouteName.ADMIN_MEMBERSHIPS.value,
            self.list_memberships,
            methods=list(ROUTE_METHODS[RouteName.ADMIN_MEMBERSHIPS]),
            operation_id="list_memberships",
            response_model=MemberList,
            responses=errors,
        )
        app.add_api_route(
            RouteName.ADMIN_MEMBERSHIP.value,
            self.membership_endpoint,
            methods=list(ROUTE_METHODS[RouteName.ADMIN_MEMBERSHIP]),
            operation_id="manage_membership",
            responses=errors,
        )
        app.add_api_route(
            RouteName.ADMIN_GRAPH_ACCOUNT.value,
            self.graph_account_endpoint,
            methods=list(ROUTE_METHODS[RouteName.ADMIN_GRAPH_ACCOUNT]),
            operation_id="manage_graph_account",
            responses=errors,
        )
        app.add_api_route(
            RouteName.ADMIN_IDENTITIES.value,
            self.create_identity,
            methods=list(ROUTE_METHODS[RouteName.ADMIN_IDENTITIES]),
            operation_id="create_team_identity",
            status_code=201,
            response_model=IdentityRecord,
            responses=errors,
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": IdentityCreate.model_json_schema()
                        }
                    },
                }
            },
        )
        app.add_api_route(
            RouteName.ADMIN_IDENTITY.value,
            self.update_identity,
            methods=list(ROUTE_METHODS[RouteName.ADMIN_IDENTITY]),
            operation_id="update_team_identity",
            response_model=IdentityRecord,
            responses=errors,
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": IdentityUpdate.model_json_schema()
                        }
                    },
                }
            },
        )
        app.add_api_route(
            RouteName.ADMIN_CREDENTIAL.value,
            self.revoke_token,
            methods=list(ROUTE_METHODS[RouteName.ADMIN_CREDENTIAL]),
            operation_id="revoke_admin_token",
            status_code=204,
            responses=errors,
        )

    async def _guard(
        self, request: Request, call: Coroutine[object, object, Response]
    ) -> Response:
        try:
            async with asyncio.timeout(10):
                return await call
        except BodyRejected as rejected:
            response = error_response(
                request_rejection(
                    rejected.reason, request_id=current_exchange().request_id
                ),
                method=request.method,
            )
            response.headers["Cache-Control"] = "no-store"
            return response
        except (TeamAuthorityInvalid, GraphAccountRejected):
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        except (
            ClientDisconnect,
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            SQLAlchemyError,
            TimeoutError,
        ):
            return _error(ApiErrorCode.UNAVAILABLE, request.method)

    def _team_principal(self) -> Principal | None:
        principal = current_exchange().principal
        if principal is None or principal.kind != "user" or not principal.team_grants:
            return None
        return principal

    def _instance_principal(self) -> Principal | None:
        principal = current_exchange().principal
        if principal is None or principal.kind != "user":
            return None
        return principal

    async def _require_instance_admin_read(self, principal: Principal) -> bool:
        async with self.database.read_snapshot() as reader:
            return await self.directory.permits_instance_admin(
                reader,
                principal.owner,
                principal.token_id,
                self.instance_admins,
                self.clock.now,
                lock=False,
            )

    async def list_memberships(self, request: Request, ns: str) -> Response:
        return await self._guard(request, self._list_memberships(request, ns))

    async def _list_memberships(self, request: Request, ns: str) -> Response:
        principal = self._team_principal()
        if principal is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        namespace_id = await authorized_namespace(
            self.database, principal, ns, NamespaceOperation.ADMIN
        )
        if namespace_id is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if request.scope["query_string"] or not await _require_empty_body(request):
            return _error(ApiErrorCode.VALIDATION, request.method)
        async with self.database.read_snapshot() as reader:
            if not await self.directory.permits_mutation(
                reader,
                principal.owner,
                principal.token_id,
                namespace_id,
                "admin",
                self.clock.now,
                lock=False,
            ):
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            person, grant = team_identity.c, team_membership.c
            statement = (
                select(
                    grant.owner_id,
                    person.enabled,
                    grant.viewer,
                    grant.operator,
                    grant.editor,
                    grant.admin,
                    grant.transcripts,
                    grant.approve,
                )
                .select_from(
                    team_membership.join(team_identity, grant.owner_id == person.id)
                )
                .where(grant.namespace_id == namespace_id)
                .order_by(grant.owner_id)
                .limit(self.max_memberships + 1)
            )
            with await reader.execute(statement) as result:
                rows = result.mappings().all()
        if len(rows) > self.max_memberships:
            return _error(ApiErrorCode.CONFLICT, request.method)
        listing = MemberList(
            members=tuple(
                MemberRecord(
                    owner_id=str(row["owner_id"]),
                    enabled=bool(row["enabled"]),
                    viewer=bool(row["viewer"]),
                    operator=bool(row["operator"]),
                    editor=bool(row["editor"]),
                    admin=bool(row["admin"]),
                    transcripts=bool(row["transcripts"]),
                    approve=bool(row["approve"]),
                )
                for row in rows
            )
        )
        return _json(listing.model_dump(mode="json"))

    async def membership_endpoint(
        self, request: Request, ns: str, owner_id: str
    ) -> Response:
        if request.method == "PUT":
            return await self._guard(
                request, self._set_membership(request, ns, owner_id)
            )
        return await self._guard(
            request, self._remove_membership(request, ns, owner_id)
        )

    async def _set_membership(
        self, request: Request, ns: str, owner_id: str
    ) -> Response:
        principal = self._team_principal()
        if principal is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        namespace_id = await authorized_namespace(
            self.database, principal, ns, NamespaceOperation.ADMIN
        )
        if namespace_id is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if (
            request.scope["query_string"]
            or not is_identifier(owner_id)
            or request.headers.getlist("content-type") != ["application/json"]
        ):
            return _error(ApiErrorCode.VALIDATION, request.method)
        flags = await read_json_body(request, MembershipFlags, MAX_ADMIN_BODY_BYTES)

        async def unit(writer: AsyncConnection) -> Response:
            await writer.scalar(
                select(namespace.c.id)
                .where(namespace.c.id == namespace_id)
                .with_for_update()
            )
            locked = await _lock_identities(writer, (principal.owner, owner_id))
            if not await self.directory.permits_mutation(
                writer,
                principal.owner,
                principal.token_id,
                namespace_id,
                "admin",
                self.clock.now,
                lock=True,
            ):
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            target_enabled = locked.get(owner_id)
            if target_enabled is None:
                return _error(ApiErrorCode.NOT_FOUND, request.method)
            existing_admin = await writer.scalar(
                select(team_membership.c.admin)
                .where(
                    team_membership.c.owner_id == owner_id,
                    team_membership.c.namespace_id == namespace_id,
                )
                .with_for_update()
            )
            now = normalise_timestamp(self.clock.now())
            if existing_admin is None:
                count = await writer.scalar(
                    select(func.count())
                    .select_from(team_membership)
                    .where(team_membership.c.owner_id == owner_id)
                )
                if type(count) is not int or count >= self.max_memberships:
                    return _error(ApiErrorCode.CONFLICT, request.method)
                await writer.execute(
                    insert(team_membership).values(
                        owner_id=owner_id,
                        namespace_id=namespace_id,
                        viewer=flags.viewer,
                        operator=flags.operator,
                        editor=flags.editor,
                        admin=flags.admin,
                        transcripts=flags.transcripts,
                        approve=flags.approve,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                if (
                    existing_admin is True
                    and target_enabled is True
                    and not flags.admin
                    and not await _has_other_enabled_admin(
                        writer, namespace_id, owner_id
                    )
                ):
                    return _error(ApiErrorCode.CONFLICT, request.method)
                await writer.execute(
                    update(team_membership)
                    .where(
                        and_(
                            team_membership.c.owner_id == owner_id,
                            team_membership.c.namespace_id == namespace_id,
                        )
                    )
                    .values(
                        viewer=flags.viewer,
                        operator=flags.operator,
                        editor=flags.editor,
                        admin=flags.admin,
                        transcripts=flags.transcripts,
                        approve=flags.approve,
                        updated_at=now,
                    )
                )
            payload: JsonObject = {
                "owner_id": owner_id,
                "viewer": flags.viewer,
                "operator": flags.operator,
                "editor": flags.editor,
                "admin": flags.admin,
                "transcripts": flags.transcripts,
                "approve": flags.approve,
            }
            await _insert_audit_event(
                writer,
                self.identifiers,
                namespace_id,
                "team.membership.updated",
                _actor(principal),
                payload,
                now,
            )
            record = MemberRecord(
                owner_id=owner_id,
                enabled=target_enabled,
                viewer=flags.viewer,
                operator=flags.operator,
                editor=flags.editor,
                admin=flags.admin,
                transcripts=flags.transcripts,
                approve=flags.approve,
            )
            return _json(record.model_dump(mode="json"))

        return await self.database.run(unit)

    async def _remove_membership(
        self, request: Request, ns: str, owner_id: str
    ) -> Response:
        principal = self._team_principal()
        if principal is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        namespace_id = await authorized_namespace(
            self.database, principal, ns, NamespaceOperation.ADMIN
        )
        if namespace_id is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if (
            request.scope["query_string"]
            or not is_identifier(owner_id)
            or not await _require_empty_body(request)
        ):
            return _error(ApiErrorCode.VALIDATION, request.method)

        async def unit(writer: AsyncConnection) -> Response:
            await writer.scalar(
                select(namespace.c.id)
                .where(namespace.c.id == namespace_id)
                .with_for_update()
            )
            locked = await _lock_identities(writer, (principal.owner, owner_id))
            if not await self.directory.permits_mutation(
                writer,
                principal.owner,
                principal.token_id,
                namespace_id,
                "admin",
                self.clock.now,
                lock=True,
            ):
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            existing_admin = await writer.scalar(
                select(team_membership.c.admin)
                .where(
                    team_membership.c.owner_id == owner_id,
                    team_membership.c.namespace_id == namespace_id,
                )
                .with_for_update(of=team_membership)
            )
            if existing_admin is None:
                return _empty(204)
            target_enabled = locked.get(owner_id) is True
            if (
                existing_admin is True
                and target_enabled
                and not await _has_other_enabled_admin(writer, namespace_id, owner_id)
            ):
                return _error(ApiErrorCode.CONFLICT, request.method)
            now = normalise_timestamp(self.clock.now())
            await writer.execute(
                delete(team_membership).where(
                    team_membership.c.owner_id == owner_id,
                    team_membership.c.namespace_id == namespace_id,
                )
            )
            await _insert_audit_event(
                writer,
                self.identifiers,
                namespace_id,
                "team.membership.removed",
                _actor(principal),
                {"owner_id": owner_id},
                now,
            )
            return _empty(204)

        return await self.database.run(unit)

    async def graph_account_endpoint(
        self, request: Request, ns: str, graph: str
    ) -> Response:
        if request.method == "GET":
            return await self._guard(
                request, self._get_graph_account(request, ns, graph)
            )
        return await self._guard(request, self._set_graph_account(request, ns, graph))

    async def _get_graph_account(
        self, request: Request, ns: str, graph: str
    ) -> Response:
        principal = self._team_principal()
        if principal is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        namespace_id = await authorized_namespace(
            self.database, principal, ns, NamespaceOperation.ADMIN
        )
        if namespace_id is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if (
            request.scope["query_string"]
            or not _valid_graph_name(graph)
            or not await _require_empty_body(request)
        ):
            return _error(ApiErrorCode.VALIDATION, request.method)
        async with self.database.read_snapshot() as reader:
            if not await self.directory.permits_mutation(
                reader,
                principal.owner,
                principal.token_id,
                namespace_id,
                "admin",
                self.clock.now,
                lock=False,
            ):
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            graph_id = await graph_id_by_name(reader, namespace_id, graph)
            if graph_id is None:
                return _error(ApiErrorCode.NOT_FOUND, request.method)
            row = (
                await reader.execute(
                    select(
                        graph_account_revision.c.revision,
                        graph_account_revision.c.enabled,
                    )
                    .where(graph_account_revision.c.graph_id == graph_id)
                    .order_by(graph_account_revision.c.revision.desc())
                    .limit(1)
                )
            ).one_or_none()
        if row is None:
            state = GraphAccountState(
                graph=graph, configured=False, enabled=None, revision=None
            )
        else:
            state = GraphAccountState(
                graph=graph,
                configured=True,
                enabled=bool(row[1]),
                revision=int(row[0]),
            )
        return _json(state.model_dump(mode="json"))

    async def _set_graph_account(
        self, request: Request, ns: str, graph: str
    ) -> Response:
        principal = self._team_principal()
        if principal is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        namespace_id = await authorized_namespace(
            self.database, principal, ns, NamespaceOperation.ADMIN
        )
        if namespace_id is None:
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if (
            request.scope["query_string"]
            or not _valid_graph_name(graph)
            or request.headers.getlist("content-type") != ["application/json"]
        ):
            return _error(ApiErrorCode.VALIDATION, request.method)
        body = await read_json_body(request, GraphAccountUpdate, MAX_ADMIN_BODY_BYTES)

        async def unit(writer: AsyncConnection) -> Response:
            if not await self.directory.permits_mutation(
                writer,
                principal.owner,
                principal.token_id,
                namespace_id,
                "admin",
                self.clock.now,
                lock=True,
            ):
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            graph_id = await graph_id_by_name(writer, namespace_id, graph)
            if graph_id is None:
                return _error(ApiErrorCode.NOT_FOUND, request.method)
            now = normalise_timestamp(self.clock.now())
            try:
                revision = await self.accounts.set_enabled(
                    writer, namespace_id, graph_id, body.enabled, now
                )
            except GraphAccountRejected:
                if await graph_id_by_name(writer, namespace_id, graph) is None:
                    return _error(ApiErrorCode.NOT_FOUND, request.method)
                return _error(ApiErrorCode.CONFLICT, request.method)
            await _insert_audit_event(
                writer,
                self.identifiers,
                namespace_id,
                "graph_account.updated",
                _actor(principal),
                {
                    "graph": graph,
                    "graph_id": graph_id,
                    "enabled": body.enabled,
                    "revision": revision,
                },
                now,
            )
            state = GraphAccountState(
                graph=graph,
                configured=True,
                enabled=body.enabled,
                revision=revision,
            )
            return _json(state.model_dump(mode="json"))

        return await self.database.run(unit)

    async def create_identity(self, request: Request) -> Response:
        return await self._guard(request, self._create_identity(request))

    async def _create_identity(self, request: Request) -> Response:
        principal = self._instance_principal()
        if principal is None or not await self._require_instance_admin_read(principal):
            _record_outcome("identity_create", "forbidden")
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if request.scope["query_string"] or request.headers.getlist("content-type") != [
            "application/json"
        ]:
            _record_outcome("identity_create", "validation_error")
            return _error(ApiErrorCode.VALIDATION, request.method)
        try:
            body = await read_json_body(request, IdentityCreate, MAX_ADMIN_BODY_BYTES)
        except BodyRejected:
            _record_outcome("identity_create", "validation_error")
            raise

        async def unit(writer: AsyncConnection) -> Response:
            if not await self.directory.permits_instance_admin(
                writer,
                principal.owner,
                principal.token_id,
                self.instance_admins,
                self.clock.now,
                lock=True,
            ):
                _record_outcome("identity_create", "forbidden")
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            existing = await writer.scalar(
                select(team_identity.c.id).where(
                    team_identity.c.issuer == body.issuer,
                    team_identity.c.subject == body.subject,
                )
            )
            if existing is not None:
                _record_outcome("identity_create", "conflict")
                return _error(ApiErrorCode.CONFLICT, request.method)
            now = normalise_timestamp(self.clock.now())
            owner_id = self.identifiers.new()
            await writer.execute(
                insert(team_identity).values(
                    id=owner_id,
                    issuer=body.issuer,
                    subject=body.subject,
                    enabled=body.enabled,
                    created_at=now,
                    updated_at=now,
                )
            )
            _record_outcome("identity_create", "created")
            record = IdentityRecord(owner_id=owner_id, enabled=body.enabled)
            return _json(record.model_dump(mode="json"), status=201)

        try:
            return await self.database.run(unit)
        except IntegrityError:
            _record_outcome("identity_create", "conflict")
            return _error(ApiErrorCode.CONFLICT, request.method)

    async def update_identity(self, request: Request, owner_id: str) -> Response:
        return await self._guard(request, self._update_identity(request, owner_id))

    async def _update_identity(self, request: Request, owner_id: str) -> Response:
        principal = self._instance_principal()
        if principal is None or not await self._require_instance_admin_read(principal):
            _record_outcome("identity_update", "forbidden")
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if (
            request.scope["query_string"]
            or not is_identifier(owner_id)
            or request.headers.getlist("content-type") != ["application/json"]
        ):
            _record_outcome("identity_update", "validation_error")
            return _error(ApiErrorCode.VALIDATION, request.method)
        try:
            body = await read_json_body(request, IdentityUpdate, MAX_ADMIN_BODY_BYTES)
        except BodyRejected:
            _record_outcome("identity_update", "validation_error")
            raise

        async def unit(writer: AsyncConnection) -> Response:
            locked = await _lock_identities(writer, (principal.owner, owner_id))
            if not await self.directory.permits_instance_admin(
                writer,
                principal.owner,
                principal.token_id,
                self.instance_admins,
                self.clock.now,
                lock=True,
            ):
                _record_outcome("identity_update", "forbidden")
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            if owner_id not in locked:
                _record_outcome("identity_update", "not_found")
                return _error(ApiErrorCode.NOT_FOUND, request.method)
            now = normalise_timestamp(self.clock.now())
            await writer.execute(
                update(team_identity)
                .where(team_identity.c.id == owner_id)
                .values(enabled=body.enabled, updated_at=now)
            )
            _record_outcome("identity_update", "updated")
            record = IdentityRecord(owner_id=owner_id, enabled=body.enabled)
            return _json(record.model_dump(mode="json"))

        return await self.database.run(unit)

    async def revoke_token(self, request: Request, token_id: str) -> Response:
        return await self._guard(request, self._revoke_token(request, token_id))

    async def _revoke_token(self, request: Request, token_id: str) -> Response:
        principal = self._instance_principal()
        if principal is None or not await self._require_instance_admin_read(principal):
            _record_outcome("token_revoke", "forbidden")
            return _error(ApiErrorCode.FORBIDDEN, request.method)
        if (
            request.scope["query_string"]
            or not is_identifier(token_id)
            or not await _require_empty_body(request)
        ):
            _record_outcome("token_revoke", "validation_error")
            return _error(ApiErrorCode.VALIDATION, request.method)

        async def unit(writer: AsyncConnection) -> Response:
            if not await self.directory.permits_instance_admin(
                writer,
                principal.owner,
                principal.token_id,
                self.instance_admins,
                self.clock.now,
                lock=True,
            ):
                _record_outcome("token_revoke", "forbidden")
                return _error(ApiErrorCode.FORBIDDEN, request.method)
            now = normalise_timestamp(self.clock.now())
            await self.directory.revoke(writer, token_id, now, owner_id=None)
            _record_outcome("token_revoke", "completed")
            return _empty(204)

        return await self.database.run(unit)
