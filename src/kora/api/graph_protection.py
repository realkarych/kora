import asyncio
import json
from dataclasses import asdict, dataclass
from functools import partial
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StrictInt, TypeAdapter
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_services import GraphServices
from kora.api.launchable_graphs import CheckedDetails, describe
from kora.api.run_trigger_limits import START_PREPARATION, START_READ_SECONDS
from kora.db.graph_catalog import read_graph_entries
from kora.db.graph_value_json import ObjectReader
from kora.db.protection import Protection, protection
from kora.db.protection_v1 import CANDIDATE_BYTES
from kora.db.tables import graph, graph_protection, graph_version
from kora.db.team_admin_queries import insert_team_audit_event
from kora.db.team_authentication import TeamDirectory
from kora.db.team_authorization_schema import protection_available
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import acquire_graph_snapshot
from kora.engine.locks import Scope, ScopeKind, TransitionLocks
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.errors import WireRecord
from kora.models.graphs import GRAPH_VERSION_PREFIX, Sha256Hex
from kora.models.launchable_graphs import LaunchableGraph, VersionId
from kora.models.team_admin import IdentityAllowlistEntry, UlidId
from kora.protocols.time import Clock


class ProtectionRejected(ValueError):
    pass


class InstallationChange(WireRecord):
    namespace_id: UlidId
    graph_id: UlidId
    expected_revision: Annotated[StrictInt, Field(ge=0, le=2147483647)]

    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class ProtectGraph(InstallationChange):
    action: Literal["protect"]
    expected_graph_version: VersionId
    suite_digest: Sha256Hex
    rules_digest: Sha256Hex
    decision_makers: tuple[IdentityAllowlistEntry, ...] = Field(
        min_length=1, max_length=8, repr=False
    )


class DeactivateGraph(InstallationChange):
    action: Literal["deactivate"]


ProtectionSettings = ProtectGraph | DeactivateGraph
_SETTINGS = TypeAdapter(ProtectionSettings)


def parse_protection(raw: str | None) -> ProtectionSettings | None:
    if raw is None:
        return None
    settings = _SETTINGS.validate_python(decode_strict_json(raw.encode(), 16384, 4))
    if isinstance(settings, ProtectGraph) and len(set(settings.decision_makers)) != len(
        settings.decision_makers
    ):
        raise ProtectionRejected()
    return settings


@dataclass(frozen=True, slots=True)
class PromptProfile:
    shape: str
    prompt: str
    content: str
    source: str | None


def prompt_profile(ir: str) -> PromptProfile:
    if len(ir) > CANDIDATE_BYTES:
        raise ProtectionRejected()
    document = ObjectReader(ir).object()
    graph_data = document["graph"]
    if not isinstance(graph_data, dict):
        raise ProtectionRejected()
    nodes = graph_data["nodes"]
    if not isinstance(nodes, dict) or len(nodes) != 1:
        raise ProtectionRejected()
    node = next(iter(nodes.values()))
    if not isinstance(node, dict) or not isinstance(config := node.get("config"), dict):
        raise ProtectionRejected()
    prompt = config.pop("prompt", None)
    if not isinstance(prompt, str) or any(0xD800 <= ord(c) <= 0xDFFF for c in prompt):
        raise ProtectionRejected()
    meta = document.get("meta")
    source = meta.pop("source_digest", None) if isinstance(meta, dict) else None
    shape = sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    prompt_digest = sha256(prompt.encode()).hexdigest()
    return PromptProfile(
        shape,
        prompt_digest,
        sha256((shape + prompt_digest).encode()).hexdigest(),
        source.removeprefix("sha256:") if isinstance(source, str) else None,
    )


async def working_version(
    connection: AsyncConnection, namespace_id: str, name: str
) -> tuple[str, LaunchableGraph, str]:
    entries = await read_graph_entries(connection, namespace_id, name=name, limit=1)
    if not entries or (version := entries[0].version) is None:
        raise ProtectionRejected()
    digest = await connection.scalar(
        select(graph_version.c.deployment_digest).where(
            graph_version.c.id == version.version_id
        )
    )
    if not isinstance(digest, str):
        raise ProtectionRejected()
    return (
        entries[0].graph_id,
        LaunchableGraph(
            graph=name,
            graph_version_id=GRAPH_VERSION_PREFIX + version.version_id,
            number=version.number,
        ),
        digest,
    )


async def _baseline(
    writer: AsyncConnection,
    services: GraphServices,
    namespace: str,
    settings: ProtectGraph,
    revision: int,
) -> Protection:
    namespace_id, graph_id = settings.namespace_id, settings.graph_id
    name = await writer.scalar(select(graph.c.name).where(graph.c.id == graph_id))
    if not isinstance(name, str):
        raise ProtectionRejected()
    current, release, digest = await working_version(writer, namespace_id, name)
    if (
        current != graph_id
        or release.graph_version_id != settings.expected_graph_version
        or not services.selection.team_codex
    ):
        raise ProtectionRejected()
    await GraphAccounts().require_for_skip(writer, namespace_id, graph_id, lock=True)
    for entry in settings.decision_makers:
        if await TeamDirectory().owner(writer, entry.issuer, entry.subject) is None:
            raise ProtectionRejected()
    baseline_id = release.graph_version_id.removeprefix(GRAPH_VERSION_PREFIX)
    scope = GraphResourceScope(namespace_id, graph_id, baseline_id)
    async with services.preparer.reserve() as reservation:
        if reservation is None:
            raise ProtectionRejected()
        snapshot = await acquire_graph_snapshot(
            writer, scope, START_PREPARATION.snapshot
        )
        details = await reservation.run(
            partial(describe, services.selection, namespace, release, scope, snapshot)
        )
    if (
        not isinstance(details, CheckedDetails)
        or digest != details.digests.deployment_digest
    ):
        raise ProtectionRejected()
    profile = prompt_profile(details.canonical_ir)
    return Protection(
        revision,
        namespace_id,
        graph_id,
        baseline_id,
        digest,
        profile.shape,
        profile.prompt,
        settings.suite_digest,
        settings.rules_digest,
        settings.digest(),
        True,
    )


async def configure_protection(
    services: GraphServices,
    clock: Clock,
    namespace: str,
    namespace_id: str,
    settings: ProtectionSettings,
) -> None:
    if namespace_id != settings.namespace_id:
        raise ProtectionRejected()
    deadline = asyncio.get_running_loop().time() + START_READ_SECONDS

    async def apply(writer: AsyncConnection) -> None:
        graph_id = settings.graph_id
        await TransitionLocks(writer).acquire_scopes(
            (
                Scope(ScopeKind.GLOBAL),
                Scope(ScopeKind.NAMESPACE, (namespace_id,)),
                Scope(ScopeKind.GRAPH, (graph_id,)),
            ),
            deadline=deadline,
        )
        found = await writer.scalar(
            select(graph.c.id)
            .where(graph.c.id == graph_id, graph.c.namespace_id == namespace_id)
            .with_for_update()
        )
        if found is None or not await writer.run_sync(protection_available):
            raise ProtectionRejected()
        latest = await protection(writer)
        previous = await protection(writer, graph_id)
        if previous is not None and previous.settings_digest == settings.digest():
            return
        if latest is not None and latest.enabled and latest.graph_id != graph_id:
            raise ProtectionRejected()
        if settings.expected_revision != (previous.revision if previous else 0):
            raise ProtectionRejected()
        revision = latest.revision + 1 if latest else 1
        if isinstance(settings, ProtectGraph):
            record = await _baseline(writer, services, namespace, settings, revision)
        else:
            if previous is None or not previous.enabled:
                raise ProtectionRejected()
            record = Protection(
                revision,
                namespace_id,
                graph_id,
                previous.baseline_id,
                previous.baseline_digest,
                previous.shape_digest,
                previous.prompt_digest,
                previous.suite_digest,
                previous.rules_digest,
                settings.digest(),
                False,
            )
        now = clock.now()
        await writer.execute(
            insert(graph_protection).values(**asdict(record), created_at=now)
        )
        payload: JsonObject = {
            "graph_id": graph_id,
            "revision": revision,
            "baseline_id": record.baseline_id,
            "settings_digest": record.settings_digest,
        }
        await insert_team_audit_event(
            writer,
            services.identifiers,
            namespace_id,
            "graph.protected" if record.enabled else "graph.unprotected",
            {"kind": "system", "component": "installation"},
            payload,
            now,
        )

    await services.database.run(apply)
