from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256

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


@dataclass(frozen=True, slots=True, repr=False)
class RepairPlan:
    version_id: str
    repo: str
    base: str
    path: str
    check_digest: str
    key: str
    reproduce: Callable[[], Awaitable[bool]]
    verify: Callable[[str, bytes], Awaitable[CheckedChange | None]]


def repair_evidence_matches(item: BoundApprovalItem) -> bool:
    ref = item.target_ref
    gates = item.bound_digests
    if "repair.initiator" not in gates and (
        ref is None
        or ref.pushed_by.provider_instance != "kora-local"
        or ref.pushed_by.stable_id != "kora-local-candidate"
    ):
        return True
    if (
        item.form.get("kind") != "local_repair"
        or gates.keys()
        != {
            "repair.initiator",
            "repair.check",
            "repair.original",
            "repair.replacement",
            "repair.proposal",
            "repair.diff",
            "repair.baseline",
            "repair.verification",
        }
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
