from hashlib import sha256

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import node_instance, run, wait
from kora.engine.custom_publishers import invoke
from kora.engine.report_inputs import SummarySource
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.action_status import DryRunAction, DryRunReceipt
from kora.plugins.publisher.offline import Simulation
from kora.protocols.publisher import (
    ConfluenceTarget,
    Destination,
    Grant,
    PublicationIntent,
    RepositoryTarget,
    TelegramTarget,
)
from kora.protocols.time import Clock


def target_for(destination: str) -> Destination:
    provider = destination.split(":")[0]
    if provider == "telegram":
        return TelegramTarget(name=destination, chat_id="-1", max_bytes=4096)
    if provider == "confluence":
        return ConfluenceTarget(
            name=destination, site="offline", space="DEMO", parent_page="1"
        )
    return RepositoryTarget(
        name=destination,
        kind="github" if provider == "github" else "gitlab",
        repo="offline/example",
        repository_id="1",
        account_id="1",
        base_branch="main",
    )


async def simulate(
    namespace: str,
    graph_id: str,
    node_id: str,
    source: SummarySource,
    destination: str,
    inputs: JsonObject,
) -> JsonObject:
    payload = canonical_bytes(inputs)
    digest = sha256(payload).hexdigest()
    target = target_for(destination)
    vcs = isinstance(target, RepositoryTarget)
    intent = PublicationIntent(
        grant=Grant(
            namespace_id=namespace,
            graph_id=graph_id,
            graph_version_id=source.graph_version_id,
            step=source.node_path,
            destination=destination,
        ),
        target=target,
        run_id=source.run_id,
        node_id=node_id,
        approval_id=node_id,
        approval_revision=digest,
        artifact_id=source.inputs[0].version_id if source.inputs else node_id,
        artifact_digest=digest,
        checks={"simulation": digest},
        commit=digest if vcs else None,
        base_commit="0" * 64 if vcs else None,
    )
    simulation = Simulation(target)
    if intent.commit and intent.base_commit:
        simulation.base_sha = intent.base_commit
        simulation.commits[intent.commit] = (intent.base_commit, digest)
    publisher = simulation.prepare(intent, payload)
    if vcs:
        published = await invoke(publisher, "publish")
        published.verify(intent, "published")
    result = await invoke(publisher, "create")
    result.verify(intent, "created")
    if result.status == "created" and not isinstance(target, TelegramTarget):
        result = await invoke(publisher, "lookup")
        result.verify(intent, "observed")
    return {
        "destination": destination,
        "dry_run": True,
        "status": "reconciled" if result.status == "observed" else result.status,
        "intent_digest": intent.digest(),
    }


async def record_simulation(
    connection: AsyncConnection, run_id: str, path: str, payload: bytes, clock: Clock
) -> None:
    node_id = await connection.scalar(
        select(node_instance.c.id)
        .join(run, run.c.id == node_instance.c.run_id)
        .where(
            run.c.id == run_id,
            node_instance.c.node_path == path,
            node_instance.c.top_level.is_(True),
        )
    )
    if node_id is None:
        raise ValueError("simulation node missing")
    now = clock.now()
    receipt = DryRunReceipt.model_validate_json(payload)
    action = DryRunAction.model_validate(
        receipt.model_dump()
        | {
            "action_kind": "dry_run",
            "run_id": "run_" + run_id,
            "node_instance_id": "node_" + node_id,
            "step": path,
        }
    )
    await connection.execute(
        insert(wait).values(
            id=node_id,
            node_instance_id=node_id,
            kind="simulation",
            status="resolved",
            observation=action.model_dump(mode="json"),
            created_at=now,
            updated_at=now,
        )
    )
