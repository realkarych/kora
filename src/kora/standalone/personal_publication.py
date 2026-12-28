from hashlib import sha256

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


def simulation_action(
    run_id: str, node_id: str, path: str, payload: bytes
) -> JsonObject:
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
    return action.model_dump(mode="json")
