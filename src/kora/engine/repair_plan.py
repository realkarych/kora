from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import is_identifier
from kora.db.tables import event, inbound_event, run
from kora.db.types import canonical_json
from kora.engine.webhook_start import webhook_key
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref import VcsRef
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.inbox import BoundApprovalItem


@dataclass(frozen=True, slots=True, repr=False)
class CheckedChange:
    ref: VcsRef
    diff: str
    baseline: str
    verification: str
    original_digest: str
    replacement_digest: str
    attach: Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True, repr=False)
class DraftReply:
    status: Literal["published", "created", "observed", "unknown", "refused"]
    number: int | None = None
    url: str | None = None


DraftOperation = Literal["publish", "create", "lookup"]


@dataclass(frozen=True, slots=True, repr=False)
class DraftIntent:
    digest: str
    repository: str
    account: str
    send: Callable[[DraftOperation], Awaitable[DraftReply]]

    async def publish_ref(self) -> DraftReply:
        return await self.send("publish")

    async def create_request(self) -> DraftReply:
        return await self.send("create")

    async def lookup_readonly(self) -> DraftReply:
        return await self.send("lookup")


@dataclass(frozen=True, slots=True, repr=False)
class DraftPublisher:
    destination: JsonObject
    prepare: Callable[[BoundApprovalItem], DraftIntent]


def legacy_product(repo: str, path: str) -> bool:
    return repo == "checkout" and path == "tests/test_checkout.py"


def repair_key(version: str, repo: str, base: str, path: str, check: str) -> str:
    request: JsonObject = {
        "graph_version": version,
        "repo": repo,
        "base_commit": base,
        "path": path,
        "check_sha256": check,
    }
    return "repair-" + sha256(canonical_bytes(request)).hexdigest()


def repair_delivery(key: str, label: JsonObject) -> str:
    return (
        "repair-" + sha256(canonical_bytes({"repair": key, "label": label})).hexdigest()
    )


class LabelRequest(Protocol):
    @property
    def binding_id(self) -> str: ...

    @property
    def owner_id(self) -> str: ...

    def request(self) -> JsonObject: ...


@dataclass(frozen=True, slots=True, repr=False)
class RepairPlan:
    version_id: str
    repo: str
    base: str
    path: str
    check_digest: str
    key: str
    reproduce: Callable[[], Awaitable[bool]]
    verify: Callable[[str, bytes, str], Awaitable[CheckedChange | ErrorClass | None]]
    publisher: DraftPublisher | None = None
    label: LabelRequest | None = None

    def admits(self, binding_id: str | None, owner: str, key: str) -> bool:
        if self.label is None:
            return binding_id is None and key == self.key
        return (
            binding_id == self.label.binding_id
            and owner == self.label.owner_id
            and key == self.key
        )


def review_form(
    question: str,
    diff: str,
    baseline: str,
    verification: str,
    publisher: DraftPublisher | None = None,
    label: LabelRequest | None = None,
) -> JsonObject:
    form: JsonObject = {
        "kind": "local_repair",
        "question": question,
        "diff": diff,
        "baseline": baseline,
        "verification": verification,
    }
    if label is not None:
        form["request"] = label.request()
    if publisher is not None:
        form["question"] = (
            "Open one draft PR for this verified change on GitHub?"
            if publisher.destination["mode"] == "github"
            else "Open one draft PR for this verified change in the GitHub simulation?"
        )
        form["destination"] = publisher.destination
    return form


def _label_key(item: BoundApprovalItem) -> str | None:
    request = item.form.get("request")
    numbers = {
        "repository_id",
        "issue_id",
        "issue_number",
        "sender_id",
        "run_id",
        "attempt",
    }
    if not isinstance(request, dict):
        return None
    fields = numbers | {"owner_id", "binding_id"}
    if request.keys() not in (fields, fields | {"product_key"}):
        return None
    owner, binding = request["owner_id"], request["binding_id"]
    destination = item.form.get("destination")
    check = item.bound_digests.get("repair.check")
    ref = item.target_ref
    if (
        not isinstance(owner, str)
        or not is_identifier(owner)
        or not isinstance(binding, str)
        or not is_identifier(binding)
        or sha256(owner.encode()).hexdigest()
        != item.bound_digests.get("repair.initiator")
        or check is None
        or ref is None
        or len(ref.base_commit) != 40
        or len(ref.changed_paths) != 1
        or isinstance(destination, dict)
        and destination.get("repository_id") != request["repository_id"]
    ):
        return None
    label: JsonObject = {"binding_id": binding, "owner_id": owner}
    for name in numbers:
        value = request[name]
        if (
            not isinstance(value, str)
            or not value.isascii()
            or not value.isdecimal()
            or value.startswith("0")
            or len(value) > 19
            or int(value) > 2**63 - 1
        ):
            return None
        label[name] = int(value)
    key = repair_key(
        item.graph_version_id,
        ref.repo,
        ref.base_commit,
        ref.changed_paths[0],
        check,
    )
    if "product_key" in request:
        if request["product_key"] != key:
            return None
    elif not legacy_product(ref.repo, ref.changed_paths[0]):
        return None
    return webhook_key(binding, repair_delivery(key, label))


def repair_evidence_matches(item: BoundApprovalItem) -> bool:
    ref = item.target_ref
    gates = item.bound_digests
    if (
        not any(name.startswith("repair.") for name in gates)
        and item.form.get("kind") != "local_repair"
        and (
            ref is None
            or ref.pushed_by.provider_instance != "kora-local"
            or ref.pushed_by.stable_id != "kora-local-candidate"
        )
    ):
        return True
    if (
        item.form.get("kind") != "local_repair"
        or set(item.form).difference({"destination", "request"})
        != {"kind", "question", "diff", "baseline", "verification"}
        or "destination" in item.form
        and not isinstance(item.form["destination"], dict)
        or not isinstance(item.form["question"], str)
        or gates.keys()
        != {
            "repair.initiator",
            "repair.check",
            "repair.form",
            "repair.original",
            "repair.replacement",
            "repair.proposal",
            "repair.diff",
            "repair.baseline",
            "repair.verification",
        }
        or sha256(canonical_json(item.form).encode()).hexdigest()
        != gates["repair.form"]
        or ("request" in item.form and _label_key(item) is None)
        or ref is None
        or ref.pushed_by.kind != "local_service"
        or ref.pushed_by.provider_instance != "kora-local"
        or ref.pushed_by.stable_id != "kora-local-candidate"
        or ref.branch != "kora/review/" + item.run_id.removeprefix("run_")
        or len(ref.changed_paths) != 1
    ):
        return False
    for name in ("diff", "baseline", "verification"):
        value = item.form.get(name)
        if (
            not isinstance(value, str)
            or sha256(value.encode()).hexdigest() != gates["repair." + name]
        ):
            return False
    return True


async def repair_trigger_matches(
    connection: AsyncConnection, item: BoundApprovalItem
) -> bool:
    if item.form.get("kind") != "local_repair" or "request" not in item.form:
        return True
    request = item.form["request"]
    key = _label_key(item)
    if not isinstance(request, dict) or key is None:
        return False
    trigger = run.c.trigger
    receipt = inbound_event.c
    statement = (
        select(run.c.id)
        .select_from(
            run.join(event, event.c.run_id == run.c.id).join(
                inbound_event, receipt.id == trigger["occurrence_key"].as_string()
            )
        )
        .where(
            run.c.id == item.run_id.removeprefix("run_"),
            run.c.idempotency_key == key,
            trigger["kind"].as_string() == "webhook",
            trigger["binding_id"].as_string() == request["binding_id"],
            trigger == event.c.payload["trigger"],
            receipt.idempotency_key == key,
            receipt.auth_kind == "hmac",
            receipt.namespace_id == run.c.namespace_id,
            event.c.kind == "run.created",
            event.c.actor["kind"].as_string() == "user",
            event.c.actor["owner"].as_string() == request["owner_id"],
        )
        .limit(2)
    )
    return len((await connection.scalars(statement)).all()) == 1
