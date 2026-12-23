from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import and_, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text, first_mapping
from kora.db.run_input_reads import (
    RunInputBinding,
    RunInputField,
    RunInputReadLimits,
    acquire_run_input_on_connection,
)
from kora.db.tables import (
    approval_request,
    artifact_lineage,
    artifact_version,
    eval_observation,
    graph_version,
    node_instance,
    run,
    wait,
)
from kora.engine.expiry_context import ExpiryContext, bounded_json
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_version_identity import CheckedGraphVersionIdentity
from kora.engine.run_input_values import decode_run_input_value
from kora.ir.checked_review import (
    KINDS,
    ROUTE,
    RULE,
    STOP,
    QuoteUnavailable,
    digest,
    quote_report,
)
from kora.ir.command_result import command_receipt
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.protocols.inbox import QuoteBinding, QuoteFacts


class QuotePayloadMissing(QuoteUnavailable):
    pass


def output_contract(checked: CheckedGraphVersionIdentity, name: str, kind: str) -> str:
    items = checked.values.execution_contract.get("outputs")
    if isinstance(items, list):
        for item in items:
            if (
                isinstance(item, dict)
                and item.get("path")
                == ["graph", "nodes", "quote_source", "outputs", name]
                and object_at(item, ["contract"]).get("declared_type") == kind
                and isinstance(value := item.get("contract_digest"), str)
            ):
                return value
    raise QuoteUnavailable()


@dataclass(frozen=True, slots=True, repr=False)
class Proof:
    report: JsonObject
    receipt: JsonObject
    binding: QuoteBinding

    def outputs(self) -> tuple[tuple[str, str, str, str, JsonObject], ...]:
        bind = self.binding
        return (
            (
                bind.report_id,
                "report",
                "StructuredOutput",
                bind.report_contract,
                self.report,
            ),
            (
                bind.receipt_id,
                "result",
                "CommandResult",
                bind.receipt_contract,
                self.receipt,
            ),
        )

    def validation(self) -> JsonObject:
        return {"outcome": "valid", "rule": RULE, **self.binding.model_dump()}

    async def publish(self, context: ExpiryContext, node_id: str) -> None:
        now = context.clock()
        rows: list[dict[str, object]] = []
        edges: list[dict[str, object]] = []
        for identity, name, kind, contract, data in self.outputs():
            rows.append(
                {
                    "id": identity,
                    "run_id": context.run_id,
                    "node_instance_id": node_id,
                    "output_name": name,
                    "type_name": kind,
                    "contract_digest": contract,
                    "validation_result": self.validation(),
                    "digest_selection": {"fields": [""]},
                    "digest": digest(data),
                    "payload_digest": digest(data),
                    "size": len(canonical_bytes(data)),
                    "inline": data,
                    "status": "published",
                    "payload_state": "present",
                    "created_at": now,
                    "updated_at": now,
                }
            )
            edges.append(
                {
                    "artifact_version_id": identity,
                    "input_name": "answer",
                    "consumed_artifact_version_id": self.report["summary_id"],
                    "relation": "consumed",
                    "created_at": now,
                    "updated_at": now,
                }
            )
        await context.connection.execute(insert(artifact_version), rows)
        await context.connection.execute(insert(artifact_lineage), edges)


def prepare_proof(
    checked: CheckedGraphVersionIdentity,
    report: JsonObject,
    report_id: str,
    receipt_id: str,
) -> Proof:
    prompt = object_at(checked.values.ir, ["graph", "nodes", "classify", "config"]).get(
        "prompt"
    )
    if not isinstance(prompt, str):
        raise QuoteUnavailable()
    receipt = command_receipt(sha256(RULE.encode()).hexdigest(), 0)
    return Proof(
        report,
        receipt,
        QuoteBinding(
            report_id=report_id,
            receipt_id=receipt_id,
            report_digest=digest(report),
            receipt_digest=digest(receipt),
            report_contract=output_contract(checked, "report", "StructuredOutput"),
            receipt_contract=output_contract(checked, "result", "CommandResult"),
            execution_contract=checked.pin.execution_contract_digest,
            prompt_digest=sha256(prompt.encode()).hexdigest(),
        ),
    )


async def params_for(
    connection: AsyncConnection, binding: RunInputBinding
) -> JsonObject:
    data = await acquire_run_input_on_connection(
        connection,
        binding,
        RunInputField.PARAMS,
        RunInputReadLimits(4096, 65536, 65536),
    )
    if data is None:
        raise QuoteUnavailable()
    return decode_run_input_value(data, max_bytes=65536)


async def evaluation(connection: AsyncConnection, run_id: str) -> bool:
    slot = eval_observation.c
    row = (
        await connection.execute(
            select(
                run.c.idempotency_key, graph_version.c.status, slot.plan_id, slot.slot
            )
            .select_from(
                run.join(
                    graph_version, graph_version.c.id == run.c.graph_version_id
                ).outerjoin(eval_observation, slot.run_id == run.c.id)
            )
            .where(run.c.id == run_id)
        )
    ).one_or_none()
    if row is None:
        raise QuoteUnavailable()
    if row.plan_id is not None:
        if row.idempotency_key != f"evaluation ev_{row.plan_id} {row.slot}":
            raise QuoteUnavailable()
        return True
    if row.status == "trial" or row.idempotency_key.startswith("evaluation "):
        raise QuoteUnavailable()
    return False


async def check_nodes(
    connection: AsyncConnection,
    run_id: str,
    summary_id: str,
    proof: QuoteBinding,
    *,
    matched: bool,
    reviewing: bool,
) -> str:
    trial = await evaluation(connection, run_id)
    if trial and reviewing:
        raise QuoteUnavailable()
    if not trial and not matched:
        raise QuoteUnavailable()
    report_id = proof.report_id
    node = node_instance.c
    expected: dict[str, tuple[str, JsonObject, list[str] | None]] = {
        "classify": ("succeeded", {}, None),
        "quote_source": ("succeeded", {"answer": summary_id}, None),
        ROUTE: ("succeeded", {"proof": report_id}, ["review" if matched else STOP]),
        STOP: (
            "skipped" if matched else "failed",
            {} if matched else {"proof": report_id},
            None,
        ),
        "review": ("skipped", {}, None)
        if trial
        else (
            "waiting" if reviewing else "succeeded",
            {"result": summary_id, "evidence": report_id},
            None,
        ),
    }
    rows = (
        await connection.execute(
            select(
                node.id,
                node.node_path,
                node.kind,
                node.status,
                bounded_json(node.consumed_versions, 512),
                node.branch_selection.is_(None),
                bounded_json(node.branch_selection, 512),
                node.attempt_count,
                node.current_attempt_id,
            )
            .where(
                node.run_id == run_id,
                node.node_path.in_(list(KINDS)),
                node.top_level.is_(True),
                node.subgraph_attempt == 1,
                node.trigger_rule == "all_success",
                node.deadline_expired_at.is_(None),
            )
            .limit(6)
        )
    ).all()
    identities: dict[str, str] = {}
    for identity, path, kind, status, consumed, empty, targets, count, attempt in rows:
        if (
            path not in expected
            or kind != KINDS.get(path)
            or (status, consumed, targets) != expected[path]
            or empty != (targets is None)
            or (path != "classify" and (count != 0 or attempt is not None))
        ):
            raise QuoteUnavailable()
        identities[path] = identity
    if len(rows) != len(KINDS) or identities.keys() != KINDS.keys():
        raise QuoteUnavailable()
    ids = list(identities.values())
    if await connection.scalar(
        select(1).where(node.run_id == run_id, ~node.id.in_(ids)).limit(1)
    ):
        raise QuoteUnavailable()
    if trial and (
        await connection.scalar(
            select(1).where(
                select(approval_request.c.id)
                .where(approval_request.c.node_instance_id.in_(ids))
                .exists()
                | select(wait.c.id)
                .where(wait.c.node_instance_id.in_(ids), wait.c.kind == "approval")
                .exists()
            )
        )
    ):
        raise QuoteUnavailable()
    if not trial and not reviewing:
        request = approval_request.c
        approved = (
            select(1)
            .select_from(approval_request.join(wait, request.wait_id == wait.c.id))
            .where(
                request.id == identities["review"],
                request.node_instance_id == identities["review"],
                request.context_artifact_version_id == summary_id,
                request.channel == "inbox",
                request.approver.is_not(None),
                request.status == "approved",
                request.response["decision"].as_string() == "approve",
                request.response["revision"].as_string()
                == request.bound_digests["review"].as_string(),
                request.form["proof"] == proof.model_dump(),
                wait.c.kind == "approval",
                wait.c.status == "resolved",
                wait.c.node_instance_id == identities["review"],
            )
        )
        if await connection.scalar(approved) is None:
            raise QuoteUnavailable()
    return identities["quote_source"]


async def read_quote(
    connection: AsyncConnection,
    run: RunInputBinding,
    summary_id: str,
    summary_digest: str,
    *,
    reviewing: bool,
    checked: CheckedGraphVersionIdentity | None = None,
    binding: QuoteBinding | None = None,
) -> QuoteFacts:
    params = await params_for(connection, run)
    saved = artifact_version.c
    raw = await connection.scalar(
        select(bounded_json(saved.inline, 4096)).where(
            saved.id == summary_id,
            saved.run_id == run.run_id,
            saved.digest == summary_digest,
            saved.payload_digest == summary_digest,
            saved.payload_state == "present",
            saved.status == "published",
            saved.type_name == "StructuredOutput",
            saved.output_name == "summary",
        )
    )
    answer = parse_json_object(raw, max_bytes=4096)
    if digest(answer) != summary_digest:
        raise QuoteUnavailable()
    report = quote_report(params, answer, run.run_id, summary_id)
    matched = report["matched"] is True
    node = node_instance.c
    outputs = (
        await connection.execute(
            select(saved.output_name, saved.id)
            .join(node_instance, node.id == saved.node_instance_id)
            .where(node.run_id == run.run_id, node.node_path == "quote_source")
            .limit(3)
        )
    ).all()
    versions = {name: identity for name, identity in outputs}
    if len(outputs) != 2 or versions.keys() != {"report", "result"}:
        raise QuoteUnavailable()
    if checked is not None:
        proof = prepare_proof(checked, report, versions["report"], versions["result"])
    elif binding is not None:
        proof = Proof(
            report, command_receipt(sha256(RULE.encode()).hexdigest(), 0), binding
        )
        if (
            digest(report) != binding.report_digest
            or digest(proof.receipt) != binding.receipt_digest
        ):
            raise QuoteUnavailable()
    else:
        raise QuoteUnavailable()
    owner = await check_nodes(
        connection,
        run.run_id,
        summary_id,
        proof.binding,
        matched=matched,
        reviewing=reviewing,
    )
    missing = False
    for identity, name, kind, contract, data in proof.outputs():
        valid = and_(
            saved.id == identity,
            saved.node_instance_id == owner,
            saved.run_id == run.run_id,
            saved.attempt_id.is_(None),
            saved.worker_id.is_(None),
            saved.storage_ref.is_(None),
            saved.output_name == name,
            saved.type_name == kind,
            saved.contract_digest == contract,
            saved.validation_result == proof.validation(),
            saved.digest_selection == {"fields": [""]},
            saved.status == "published",
            or_(
                saved.payload_state == "present",
                and_(
                    saved.payload_state.in_(("missing", "expired")),
                    saved.inline.is_(None),
                ),
            ),
            saved.size == len(canonical_bytes(data)),
            saved.digest == digest(data),
            saved.payload_digest == digest(data),
        )
        row = await first_mapping(
            connection,
            select(
                saved.payload_state, bounded_text(connection, saved.inline, 4096)
            ).where(valid),
        )
        if row is None:
            raise QuoteUnavailable()
        inline = row["inline"]
        if row["payload_state"] != "present":
            missing = True
        elif not isinstance(inline, str) or not same_descriptor(
            decode_strict_json(inline.encode(), 4096, 32), data
        ):
            raise QuoteUnavailable()
    edge = artifact_lineage.c
    edges = (
        await connection.execute(
            select(
                edge.artifact_version_id,
                edge.input_name,
                edge.consumed_artifact_version_id,
                edge.relation,
            )
            .where(edge.artifact_version_id.in_(list(versions.values())))
            .limit(3)
        )
    ).all()
    if set(edges) != {
        (identity, "answer", summary_id, "consumed") for identity in versions.values()
    }:
        raise QuoteUnavailable()
    if missing:
        raise QuotePayloadMissing()
    return QuoteFacts.model_validate(
        {
            "message": params["message"],
            "matched": matched,
            "positions": report["positions"],
            "source": report["source"],
            "quote": report["quote"],
            "source_digest": report["source_digest"],
            "proof": proof.binding,
        }
    )
