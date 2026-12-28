import asyncio
import json
import os
from hashlib import sha256
from pathlib import Path

import pytest

from kora.db.types import canonical_json
from kora.engine.repair_plan import (
    CheckedChange,
    RepairPlan,
    repair_evidence_matches,
    review_form,
)
from kora.engine.webhook_start import webhook_key
from kora.ir.json import JsonObject, JsonObjectField
from kora.protocols.inbox import BoundApprovalItem
from kora.standalone.local_repair import (
    RepairLabel,
    label_delivery,
    read_repair,
    repair_key,
)
from tests.standalone.repair_socket import Peer, peer
from tests.standalone.test_repair_check import DIGEST, ORIGINAL, PROPOSAL, valid_reply
from tests.team_authorization.test_label_admission import LABEL
from tests.team_authorization.test_local_repair import checkout

__all__ = ["peer"]
VERSION = "gv_01ARZ3NDEKTSV4RRFFQ69G5FAX"
RUN = "01ARZ3NDEKTSV4RRFFQ69G5FAY"
REPO = "payments"
TARGET = "integration/test_settlement.py"


def settings(base: str, endpoint: Path, **overrides: str) -> str:
    pins = {"repo": REPO, "path": TARGET, "check_sha256": DIGEST}
    binding: JsonObject = {
        **pins,
        "binding_id": LABEL["binding_id"],
        "repository_id": LABEL["repository_id"],
        "kind": "product",
        **overrides,
    }
    return json.dumps(
        {
            **pins,
            "base_commit": base,
            "graph_version": VERSION,
            "check_socket": str(endpoint),
            "intake": binding,
        }
    )


def approval(plan: RepairPlan, change: CheckedChange) -> BoundApprovalItem:
    assert plan.label is not None
    form = review_form(
        "Review?", change.diff, change.baseline, change.verification, label=plan.label
    )
    gates = {
        "repair.initiator": sha256(plan.label.owner_id.encode()).hexdigest(),
        "repair.check": plan.check_digest,
        "repair.form": sha256(canonical_json(form).encode()).hexdigest(),
        "repair.original": change.original_digest,
        "repair.replacement": change.replacement_digest,
        "repair.proposal": sha256(PROPOSAL).hexdigest(),
        "repair.diff": sha256(change.diff.encode()).hexdigest(),
        "repair.baseline": sha256(change.baseline.encode()).hexdigest(),
        "repair.verification": sha256(change.verification.encode()).hexdigest(),
    }
    return BoundApprovalItem(
        id=RUN,
        run_id="run_" + RUN,
        graph_version_id=VERSION,
        step="review",
        channel="inbox",
        status="pending",
        deadline=None,
        context_artifact_version_id=None,
        bound_commit_sha=change.ref.commit,
        bound_digests=gates,
        observed_head_sha=change.ref.commit,
        target_ref=change.ref,
        form=JsonObjectField(form),
        cost_digest=None,
    )


@pytest.mark.asyncio
async def test_configured_product_label_binds_checker_through_commit_review(
    tmp_path: Path, peer: Peer
) -> None:
    directory, base = checkout(tmp_path, ORIGINAL.decode(), TARGET)
    label = RepairLabel.model_validate(LABEL)
    key = repair_key(VERSION, REPO, base, TARGET, DIGEST)
    expected = webhook_key(label.binding_id, label_delivery(key, label))
    plan = read_repair(
        settings(base, peer.path),
        {REPO: str(directory)},
        os.get_exec_path(),
        label=label.model_dump_json(),
    )

    async def serve_pair() -> None:
        await peer.answer(valid_reply)
        await peer.answer(valid_reply)

    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(peer.answer(valid_reply))
        reproduced = await plan.reproduce()
        tasks.create_task(serve_pair())
        change = await plan.verify(RUN, PROPOSAL, "Review?")

    assert reproduced
    assert first.result()["original"] == ORIGINAL.decode()
    assert plan.admits(label.binding_id, label.owner_id, expected)
    assert not plan.admits(label.binding_id, label.owner_id, key)
    assert isinstance(change, CheckedChange)
    assert change.ref.changed_paths == (TARGET,)
    assert change.ref.repo == REPO
    item = approval(plan, change)
    assert repair_evidence_matches(item)
    for altered in ({"repo": "checkout"}, {"changed_paths": ("tests/other.py",)}):
        wrong = change.ref.model_copy(update=altered)
        assert not repair_evidence_matches(
            item.model_copy(update={"target_ref": wrong})
        )


def test_configured_intake_refuses_substitution(tmp_path: Path, peer: Peer) -> None:
    directory, base = checkout(tmp_path, ORIGINAL.decode(), TARGET)
    pins = [
        settings(base, peer.path, repo="another"),
        settings(base, peer.path, path="tests/other.py"),
        settings(base, peer.path, check_sha256="0" * 64),
        settings(base, peer.path, kind="graph_improvement"),
        settings(base, peer.path, binding_id=RUN),
    ]

    for raw in pins:
        with pytest.raises(ValueError, match="invalid repair label|intake.kind"):
            read_repair(
                raw, {REPO: str(directory)}, os.get_exec_path(), label=json.dumps(LABEL)
            )

    with pytest.raises(BlockingIOError):
        peer.listener.accept()
