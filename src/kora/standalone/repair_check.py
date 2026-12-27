import asyncio
import re
import secrets
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import ClassVar, Literal

from kora.ir.json import JsonObject
from kora.observability.errors import clear_exception_details, raise_safe
from kora.standalone.repair_transport import (
    RepairTransport,
    TransportReason,
    TransportRefused,
)

FILE_BYTES = 64 * 1024
PROPOSAL_BYTES = 4 * 1024
REPORT_BYTES = 2 * 1024
RESPONSE_FIELDS = {
    "version",
    "nonce",
    "check_sha256",
    "original_sha256",
    "proposal_sha256",
    "status",
    "replacement",
    "report",
}
Reason = Literal[
    TransportReason,
    "unavailable",
    "timeout",
    "binding_mismatch",
    "not_reproduced",
    "rejected",
]


class RepairCheckRefused(ValueError):
    def __init__(self, reason: Reason) -> None:
        self.reason: Reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True, repr=False)
class CheckResult:
    replacement: bytes | None
    report: str


def _text(value: bytes, limit: int) -> str:
    if type(value) is not bytes or len(value) > limit or b"\x00" in value:
        raise RepairCheckRefused("invalid_input")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        raise_safe(RepairCheckRefused("invalid_input"))


def _result(
    reply: JsonObject, nonce: str, digest: str, original: bytes, proposal: bytes | None
) -> CheckResult:
    if reply.keys() != RESPONSE_FIELDS:
        raise RepairCheckRefused("invalid_response")
    if (
        type(reply["version"]) is not int
        or reply["version"] != 1
        or reply["nonce"] != nonce
        or reply["check_sha256"] != digest
        or reply["original_sha256"] != sha256(original).hexdigest()
        or reply["proposal_sha256"]
        != (None if proposal is None else sha256(proposal).hexdigest())
    ):
        raise RepairCheckRefused("binding_mismatch")
    report = reply["report"]
    if (
        not isinstance(report, str)
        or not report.strip()
        or not report.isprintable()
        or len(report.encode("utf-8")) > REPORT_BYTES
    ):
        raise RepairCheckRefused("invalid_response")
    status, replacement = reply["status"], reply["replacement"]
    if status == "verified" and proposal is not None and isinstance(replacement, str):
        changed = replacement.encode("utf-8")
        if len(changed) <= FILE_BYTES and changed != original:
            return CheckResult(changed, report)
    elif replacement is None:
        if status == "reproduced" and proposal is None:
            return CheckResult(None, report)
        if status == "not_reproduced" and proposal is None:
            raise RepairCheckRefused("not_reproduced")
        if status == "rejected":
            raise RepairCheckRefused("rejected")
    raise RepairCheckRefused("invalid_response")


@dataclass(frozen=True, slots=True, repr=False)
class RepairCheck:
    path: Path
    digest: str
    _transport: RepairTransport = field(init=False)
    _timeout_seconds: ClassVar[float] = 30.0

    def __post_init__(self) -> None:
        if type(self.digest) is not str or not re.fullmatch(
            "[0-9a-f]{64}", self.digest
        ):
            raise RepairCheckRefused("invalid_input")
        try:
            object.__setattr__(self, "_transport", RepairTransport(self.path))
        except TransportRefused as error:
            raise_safe(RepairCheckRefused(error.reason))

    async def _exchange(
        self, original: bytes, proposal: bytes | None, deadline: float
    ) -> CheckResult:
        nonce = secrets.token_hex(16)
        request: JsonObject = {
            "version": 1,
            "nonce": nonce,
            "check_sha256": self.digest,
            "original": _text(original, FILE_BYTES),
            "proposal": None if proposal is None else _text(proposal, PROPOSAL_BYTES),
        }
        reply = await self._transport.exchange(request, deadline)
        result = _result(reply, nonce, self.digest, original, proposal)
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        return result

    async def check(self, *, original: bytes, proposal: bytes | None) -> CheckResult:
        """Send one bound check to the configured local verifier."""
        deadline = asyncio.get_running_loop().time() + self._timeout_seconds
        reason: Reason
        try:
            return await self._exchange(original, proposal, deadline)
        except asyncio.CancelledError as cancelled:
            clear_exception_details(cancelled)
            del self, original, proposal
            raise
        except (RepairCheckRefused, TransportRefused) as error:
            reason = error.reason
        except TimeoutError:
            reason = "timeout"
        except OSError:
            reason = "unavailable"
        del self, original, proposal
        raise_safe(RepairCheckRefused(reason))
