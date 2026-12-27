from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from kora.db.types import canonical_json
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref import VcsRef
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


def review_form(
    question: str,
    diff: str,
    baseline: str,
    verification: str,
    publisher: DraftPublisher | None = None,
) -> JsonObject:
    form: JsonObject = {
        "kind": "local_repair",
        "question": question,
        "diff": diff,
        "baseline": baseline,
        "verification": verification,
    }
    if publisher is not None:
        form["question"] = (
            "Open one draft PR for this verified change on GitHub?"
            if publisher.destination["mode"] == "github"
            else "Open one draft PR for this verified change in the GitHub simulation?"
        )
        form["destination"] = publisher.destination
    return form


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
        or set(item.form).difference({"destination"})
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
