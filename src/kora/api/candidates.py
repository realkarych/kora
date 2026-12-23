import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.console_routes import ConsoleRoutes
from kora.api.errors import (
    DependencyRetryContext,
    definitive_error,
    dependency_unavailable,
    internal_error,
    lock_timeout_error,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment import PreparedDeployment
from kora.api.graph_deployment_route import (
    BodyRejected,
    prepare_submission,
    read_bytes,
    read_json_body,
)
from kora.api.graph_protection import (
    ProtectGraph,
    ProtectionRejected,
    ProtectionSettings,
    WorkingVersionMissing,
    prompt_profile,
    supports_protection,
    working_version,
)
from kora.api.graph_services import GraphServices
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import DatabaseSnapshotRejected, DatabaseWriterRejected
from kora.db.graph_catalog import GRAPH_NAME, InvalidGraphEntry
from kora.db.graph_deployment_reads import active_version_by_deployment_digest
from kora.db.graph_value_json import GraphValueRejected
from kora.db.namespace_reads import (
    InvalidNamespacePolicy,
    granted_namespace_id,
    read_namespace_secret_policy,
)
from kora.db.protection import Protection, protection
from kora.db.protection_v1 import CANDIDATE_BYTES
from kora.db.release_candidates import (
    CandidateStorageMismatch,
    StoredCandidate,
    candidate_by_content,
    candidate_history,
    insert_candidate,
)
from kora.db.team_admin_queries import insert_team_audit_event
from kora.db.team_authentication import (
    CandidateAccess,
    TeamAuthorityInvalid,
    TeamDirectory,
)
from kora.db.team_authorization_schema import protection_available
from kora.db.transactions import writer_transaction
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
)
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.locks import (
    LockError,
    Scope,
    ScopeDeadlineExpired,
    ScopeKind,
    TransitionLocks,
)
from kora.models.candidates import (
    MAX_CANDIDATES,
    Candidate,
    CandidateStatus,
    StageCandidate,
)
from kora.models.errors import ApiErrorCode as Code
from kora.models.errors import ApiErrorEnvelope
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock


class SessionExpired(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Access:
    principal: Principal
    active: Callable[[], bool] | None = None
    browser: bool = False

    def check(self) -> None:
        if self.active is not None and not self.active():
            raise SessionExpired()

    async def current(
        self, connection: AsyncConnection, namespace: str, clock: Clock, *, lock: bool
    ) -> CandidateAccess:
        self.check()
        authority = await TeamDirectory().candidate_access(
            connection,
            self.principal.owner,
            namespace,
            None if self.browser else self.principal.token_id,
            lock=lock,
        )
        self.check()
        if authority is None or authority.expires_at <= clock.now():
            raise TeamAuthorityInvalid()
        if lock:

            def check() -> None:
                self.check()
                if authority.expires_at <= clock.now():
                    raise TeamAuthorityInvalid()

            writer_transaction(connection).before_commit(check)
        return authority

    async def require_editor(
        self, writer: AsyncConnection, namespace: str, clock: Clock
    ) -> None:
        authority = await self.current(writer, namespace, clock, lock=True)
        if not authority.editor:
            raise TeamAuthorityInvalid()


def candidate_receipt(row: StoredCandidate, name: str) -> Candidate:
    return Candidate(
        candidate_id="rc_" + row.id,
        graph=name,
        number=row.number,
        registered_revision=row.revision,
        author_id=row.author_id,
        created_at=row.created_at,
        ir_digest=row.ir_digest,
        execution_contract_digest=row.execution_contract_digest,
        deployment_digest=row.deployment_digest,
        source_digest=row.source_digest,
    )


@dataclass(frozen=True, slots=True)
class CandidateRoutes:
    services: GraphServices
    clock: Clock
    settings: ProtectionSettings | None
    console: ConsoleRoutes

    def configured(self, record: Protection, current: str, digest: str) -> bool:
        return (
            record.enabled
            and isinstance(self.settings, ProtectGraph)
            and supports_protection(self.services)
            and self.settings.digest(self.services.selection.harness)
            == record.settings_digest
            and self.settings.namespace_id == record.namespace_id
            and self.settings.graph_id == record.graph_id
            and self.settings.suite_digest == record.suite_digest
            and self.settings.rules_digest == record.rules_digest
            and GRAPH_VERSION_PREFIX + record.baseline_id == current
            and record.baseline_digest == digest
        )

    async def status(
        self, access: Access, namespace: str, name: str
    ) -> CandidateStatus:
        async with self.services.database.read_snapshot() as reader:
            authority = await access.current(reader, namespace, self.clock, lock=False)
            if not (authority.viewer or authority.editor):
                raise TeamAuthorityInvalid()
            graph_id, release, digest = await working_version(reader, namespace, name)
            record = await protection(reader, graph_id)
            ready = record is not None and self.configured(
                record, release.graph_version_id, digest
            )
            if ready:
                try:
                    await GraphAccounts().require_for_skip(
                        reader, namespace, graph_id, lock=False
                    )
                except GraphAccountRejected:
                    ready = False
            reviewer = (
                ready
                and authority.editor
                and authority.viewer
                and authority.transcripts
                and isinstance(self.settings, ProtectGraph)
                and any(
                    (entry.issuer, entry.subject)
                    == (authority.issuer, authority.subject)
                    for entry in self.settings.decision_makers
                )
            )
            rows = await candidate_history(reader, graph_id, MAX_CANDIDATES)
            history = tuple(candidate_receipt(row, name) for row in rows)
        access.check()
        if authority.expires_at <= self.clock.now():
            raise TeamAuthorityInvalid()
        return CandidateStatus(
            namespace_id=namespace,
            graph_id=graph_id,
            graph=name,
            default_version=release.graph_version_id,
            revision=record.revision if record else 0,
            mode="protected"
            if ready
            else "locked"
            if record and record.enabled
            else "unprotected",
            suite_digest=record.suite_digest if record and record.enabled else None,
            rules_digest=record.rules_digest if record and record.enabled else None,
            can_stage=ready and authority.editor,
            decision_maker=reviewer,
            candidates=history,
        )

    async def stage(
        self,
        access: Access,
        namespace: str,
        deployment: PreparedDeployment,
        expected: int,
    ) -> Candidate | Code:
        name = deployment.graph_name
        logical = deployment.inputs.logical
        profile = prompt_profile(logical.canonical_ir, self.services.selection.harness)
        async with self.services.database.transaction() as writer:
            await TransitionLocks(writer).acquire_scopes(
                (Scope(ScopeKind.NAMESPACE, (namespace,)),),
                deadline=asyncio.get_running_loop().time() + START_READ_SECONDS,
            )
            await access.require_editor(writer, namespace, self.clock)
            graph_id, release, digest = await working_version(writer, namespace, name)
            record = await protection(writer, graph_id)
            if (
                record is None
                or record.revision != expected
                or not self.configured(record, release.graph_version_id, digest)
                or not await writer.run_sync(protection_available)
                or deployment.secret_policy
                != await read_namespace_secret_policy(writer, namespace)
            ):
                return Code.CONFLICT
            if (
                profile.shape != record.shape_digest
                or profile.prompt == record.prompt_digest
            ):
                return Code.VALIDATION
            await GraphAccounts().require_for_skip(
                writer, namespace, graph_id, lock=True
            )
            prior = await candidate_by_content(
                writer, graph_id, profile.content, logical.canonical_ir
            )
            digests = logical.digests
            if prior is not None:
                existing, matches = prior
                if (
                    not matches
                    or existing.deployment_digest != digests.deployment_digest
                    or existing.ir_digest != digests.ir_digest
                    or existing.execution_contract_digest
                    != digests.execution_contract_digest
                    or existing.source_digest != profile.source
                ):
                    return Code.CONFLICT
                return candidate_receipt(existing, name)
            if (
                await active_version_by_deployment_digest(
                    writer, graph_id, digests.deployment_digest
                )
                is not None
            ):
                return Code.CONFLICT
            recent = await candidate_history(writer, graph_id, MAX_CANDIDATES)
            if len(recent) == MAX_CANDIDATES and recent[-1].revision == expected:
                return Code.CONFLICT
            now = self.clock.now()
            identity = self.services.identifiers.new()
            user = access.principal
            record_to_insert = StoredCandidate(
                id=identity,
                graph_id=graph_id,
                revision=expected,
                number=recent[0].number + 1 if recent else 1,
                author_id=user.owner,
                created_at=now,
                content_digest=profile.content,
                source_digest=profile.source,
                ir_digest=digests.ir_digest,
                deployment_digest=digests.deployment_digest,
                execution_contract_digest=digests.execution_contract_digest,
            )
            await insert_candidate(writer, record_to_insert, logical.canonical_ir)
            receipt = candidate_receipt(record_to_insert, name)
            await insert_team_audit_event(
                writer,
                self.services.identifiers,
                namespace,
                "graph.candidate_registered",
                {"kind": "user", "owner": user.owner, "token_id": user.token_id},
                {
                    "graph_id": graph_id,
                    "revision": expected,
                    "candidate_id": receipt.candidate_id,
                },
                now,
            )
            return receipt

    async def handle(
        self, request: Request, ns: str, name: str
    ) -> Response | CandidateStatus | Candidate | Code | ApiErrorEnvelope:
        active = None
        browser = False
        if current_exchange().route == RouteName.CONSOLE_CANDIDATES:
            session = await self.console.operation_session(request)
            if isinstance(session, Response):
                return session
            active, browser = session
        user = current_exchange().principal
        if user is None or not user.team_grants:
            return Code.FORBIDDEN
        access = Access(user, active, browser)
        grants = authorized_namespace_ids(user, NamespaceOperation.PUBLISH)
        if request.method == "GET":
            grants += authorized_namespace_ids(user, NamespaceOperation.READ)
        async with self.services.database.read_transaction() as reader:
            namespace = await granted_namespace_id(reader, ns, grants)
        if namespace is None:
            return Code.FORBIDDEN
        if request.scope["query_string"]:
            return Code.VALIDATION
        try:
            GRAPH_NAME.validate_python(name)
        except ValueError:
            return Code.VALIDATION
        if request.method == "GET":
            await read_bytes(request, 0)
            return await self.status(access, namespace, name)
        if (
            not isinstance(self.settings, ProtectGraph)
            or self.settings.namespace_id != namespace
            or not supports_protection(self.services)
        ):
            return Code.CONFLICT
        if request.headers.getlist("content-type") != ["application/json"]:
            return Code.VALIDATION
        body = await read_json_body(request, StageCandidate, CANDIDATE_BYTES)
        prepared = await prepare_submission(self.services, namespace, ns, name, body)
        if isinstance(prepared, ApiErrorEnvelope):
            return prepared
        staged = await self.stage(access, namespace, prepared, body.expected_revision)
        access.check()
        return staged

    async def endpoint(self, request: Request, ns: str, graph: str) -> Response:
        request_id = current_exchange().request_id
        try:
            result = await self.handle(request, ns, graph)
        except BodyRejected as error:
            result = error.envelope(request_id)
        except SessionExpired:
            result = Code.UNAUTHENTICATED
        except TeamAuthorityInvalid:
            result = Code.FORBIDDEN
        except WorkingVersionMissing:
            result = Code.NOT_FOUND
        except ProtectionRejected:
            result = Code.VALIDATION
        except (
            InvalidGraphEntry,
            CandidateStorageMismatch,
            InvalidNamespacePolicy,
            GraphValueRejected,
            ValidationError,
        ):
            result = internal_error(request_id=request_id)
        except GraphAccountRejected:
            result = Code.CONFLICT
        except ScopeDeadlineExpired:
            result = lock_timeout_error(request_id=request_id)
        except (
            ClaimSourcesRejected,
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            SQLAlchemyError,
            LockError,
        ):
            result = dependency_unavailable(
                DependencyRetryContext.READ
                if request.method == "GET"
                else DependencyRetryContext.UNKNOWN_OUTCOME,
                request_id=request_id,
            )
        if isinstance(result, Response):
            return result
        if isinstance(result, Code):
            result = definitive_error(result, request_id=request_id)
        if isinstance(result, ApiErrorEnvelope):
            return error_response(result, method=request.method)
        return JSONResponse(result.model_dump(mode="json"))

    def register(self, app: FastAPI) -> None:
        for method, model, operation in (
            ("GET", CandidateStatus, "candidate_status"),
            ("POST", Candidate, "stage_candidate"),
        ):
            app.add_api_route(
                RouteName.CANDIDATES.value,
                self.endpoint,
                methods=[method],
                operation_id=operation,
                response_model=model,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 422, 500, 503)
                },
                openapi_extra={
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": StageCandidate.model_json_schema()
                            }
                        },
                    }
                }
                if method == "POST"
                else None,
            )
        app.add_api_route(
            RouteName.CONSOLE_CANDIDATES.value,
            self.endpoint,
            methods=["GET", "POST"],
            include_in_schema=False,
        )
