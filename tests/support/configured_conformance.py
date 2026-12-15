import json
import os
import sys
from collections.abc import Generator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import pytest
from pydantic import StrictBool, StrictInt, StrictStr, TypeAdapter, ValidationError

from kora.cli.conformance import CommandResult
from kora.conformance.diagnostics import HelperExit, RemovalPhase
from kora.conformance.io_helper import HelperError, read_journal
from kora.ir.json import JsonObject, JsonObjectField
from kora.protocols.common import BoundaryModel
from kora.protocols.lifetime import (
    CleanupOutcome,
    InvocationId,
    ResourceState,
    Revision,
)
from kora.runner.filesystem import (
    DirectoryAnchor,
    DirectoryIdentity,
    FilesystemError,
    open_private_directory,
)
from tests.support.provider_tooling import (
    InstalledTooling,
    build_fixture_wheel,
    copy_core_wheel,
    install_tooling,
    prepare_wheelhouse,
)


class FinalRemovalLog(BoundaryModel):
    schema_version: StrictInt
    timestamp: StrictStr
    level: Literal["DEBUG"]
    component: Literal["conformance.lifetime"]
    event: Literal["conformance.lifetime.final_removal_unknown"]
    message: StrictStr
    logger: StrictStr
    instance_id: StrictStr
    invocation_id: InvocationId
    revision: Revision
    requested: StrictBool
    reply: RemovalPhase
    reap: RemovalPhase
    release: RemovalPhase

    def project(self) -> str:
        return (
            f"requested={self.requested}, reply={self.reply.value}, "
            f"reap={self.reap.value}, release={self.release.value}"
        )

    def credible_order(self) -> bool:
        if not self.requested:
            return (self.reply, self.reap, self.release) == (
                RemovalPhase.UNCONFIRMED,
            ) * 3
        if self.reply in LATE_REPLY_PHASES and self.reap in BEFORE_REAP_PHASES:
            return False
        if self.release is RemovalPhase.BEFORE:
            return (
                self.reply is RemovalPhase.BEFORE and self.reap is RemovalPhase.BEFORE
            )
        if self.release is RemovalPhase.LATE:
            return self.reply in POSITIVE_PHASES and self.reap in POSITIVE_PHASES
        return True


class FinalRemovalExitLog(FinalRemovalLog):
    helper_exit: HelperExit
    owner_signal_sent: StrictBool

    def project(self) -> str:
        return (
            f"{super().project()}, helper_exit={self.helper_exit.value}, "
            f"owner_signal_sent={self.owner_signal_sent}"
        )

    def credible_order(self) -> bool:
        return (
            self.reap
            in (
                RemovalPhase.NONZERO_BEFORE,
                RemovalPhase.NONZERO_LATE,
            )
            and super().credible_order()
        )


LOG_RECORD: TypeAdapter[JsonObjectField] = TypeAdapter(JsonObjectField)
POSITIVE_PHASES = frozenset((RemovalPhase.BEFORE, RemovalPhase.LATE))
LATE_REPLY_PHASES = frozenset((RemovalPhase.LATE, RemovalPhase.REFUSED_LATE))
BEFORE_REAP_PHASES = frozenset((RemovalPhase.BEFORE, RemovalPhase.NONZERO_BEFORE))


def unique_log_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate JSON fields")
    return fields


def observe_final_removal(stderr: bytes, report: CommandResult) -> str:
    closure = report.cleanup
    if (
        not 0 < len(stderr) <= 65536
        or not stderr.endswith(b"\n")
        or closure is None
        or closure.resource_id is not None
        or closure.state is not CleanupOutcome.UNKNOWN
        or closure.invocation_id != report.invocation_id
        or closure.cleanup_reference is None
        or closure.cleanup_reference.invocation_id != report.invocation_id
    ):
        return "unavailable"
    result: FinalRemovalLog | None = None
    lines = stderr.splitlines()
    if len(lines) > 256:
        return "unavailable"
    for line in lines:
        if len(line) > 4096:
            return "unavailable"
        try:
            payload: object = json.loads(line, object_pairs_hook=unique_log_fields)
            record = LOG_RECORD.validate_python(payload)
            if record.get("event") != "conformance.lifetime.final_removal_unknown":
                continue
            if "helper_exit" in record or "owner_signal_sent" in record:
                observed = FinalRemovalExitLog.model_validate(record)
            else:
                observed = FinalRemovalLog.model_validate(record)
        except (ValueError, RecursionError):
            return "unavailable"
        if (
            result is not None
            or observed.schema_version != 1
            or observed.invocation_id != closure.invocation_id
            or observed.revision != closure.revision
            or observed.reply
            in (RemovalPhase.NONZERO_BEFORE, RemovalPhase.NONZERO_LATE)
            or observed.reap in (RemovalPhase.REFUSED_BEFORE, RemovalPhase.REFUSED_LATE)
            or observed.release not in (*POSITIVE_PHASES, RemovalPhase.UNCONFIRMED)
            or not observed.credible_order()
        ):
            return "ambiguous"
        result = observed
    return "unavailable" if result is None else result.project()


@dataclass(frozen=True)
class JournalObservation:
    state: Literal[
        "unavailable", "mismatch", "invocation_absent", "journal_absent", "visible"
    ]
    revision: int | None = None
    terminal_inventory: bool = False


def installed_conformance_state(home: Path) -> Path:
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform == "linux":
        base = home / ".local" / "state"
    else:
        raise ValueError("unsupported conformance test platform")
    return base / "kora" / "conformance"


def installed_state_root_identity(state_root: Path) -> DirectoryIdentity | None:
    try:
        root = DirectoryAnchor.open_path(state_root)
        try:
            return root.identity
        finally:
            root.close()
    except (OSError, FilesystemError):
        return None


def observe_installed_journal(
    state_root: Path,
    original_state_root: DirectoryIdentity | None,
    runtime_root: Path,
    report: CommandResult,
) -> JournalObservation:
    closure = report.cleanup
    if (
        closure is None
        or closure.state is not CleanupOutcome.UNKNOWN
        or closure.resource_id is not None
        or closure.invocation_id != report.invocation_id
        or closure.cleanup_reference is None
        or closure.cleanup_reference.invocation_id != closure.invocation_id
        or runtime_root.parent != state_root / closure.invocation_id
    ):
        return JournalObservation("mismatch")
    if original_state_root is None:
        return JournalObservation("unavailable")
    name = closure.invocation_id
    try:
        with ExitStack() as resources:
            root = DirectoryAnchor.open_path(state_root)
            resources.callback(root.close)
            if root.identity != original_state_root:
                return JournalObservation("mismatch")
            try:
                invocation = open_private_directory(root, name)
            except FileNotFoundError:
                return JournalObservation("invocation_absent")
            resources.callback(invocation.close)
            try:
                snapshot = read_journal(invocation)
            except FileNotFoundError:
                return JournalObservation("journal_absent")
            if (
                snapshot.invocation_id != name
                or snapshot.generation != 1
                or snapshot.root != root.identity
                or snapshot.directory != invocation.identity
                or snapshot.ancestors != root.ancestors
                or snapshot.revision > closure.revision
            ):
                return JournalObservation("mismatch")
            terminal_inventory = (
                snapshot.revision == closure.revision
                and snapshot.original_outcome is closure.original_outcome
                and not snapshot.admission_open
                and bool(snapshot.entries)
                and not snapshot.pending_effects
                and all(
                    entry.state is ResourceState.CLOSED for entry in snapshot.entries
                )
            )
            return JournalObservation("visible", snapshot.revision, terminal_inventory)
    except (OSError, FilesystemError, HelperError, ValidationError):
        return JournalObservation("unavailable")


def vcs_configuration(root: Path) -> JsonObject:
    principal: JsonObject = {
        "provider_instance": "fixture-git",
        "stable_id": "fixture-publisher",
        "display_name": "Fixture publisher",
    }
    return {
        "remotes": {
            "local": {
                "path": str(root / "remote.git"),
                "binding": "fixture-binding",
                "binding_revision": 1,
                "credential_mode": "local_credential_free",
                "principal": principal,
            },
            "gone": {
                "path": str(root / "gone.git"),
                "binding": "gone-binding",
                "binding_revision": 1,
                "credential_mode": "local_credential_free",
                "principal": principal,
            },
        },
        "identity": {"name": "Fixture", "email": "fixture@example.invalid"},
        "tool_path": list(os.environ["PATH"].split(":")),
    }


@pytest.fixture(scope="module")
def installed_conformance(core_wheel: Path) -> Generator[InstalledTooling]:
    with TemporaryDirectory(prefix="kora-installed-", dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        wheelhouse = root / "dependencies"
        wheelhouse.mkdir()
        prepare_wheelhouse(wheelhouse, conformance=True, postgres=True)
        copy_core_wheel(core_wheel, wheelhouse)
        fixture = build_fixture_wheel(
            root,
            {
                "secrets.configured": (
                    "kora_tooling_fixture.configured_secrets:configured"
                ),
                "secrets.blocked": "kora_tooling_fixture.blocked_metadata:blocked",
                "policy.unrelated": (
                    "kora_tooling_fixture.noisy_import:provider_metadata"
                ),
                "policy.configured": (
                    "kora_tooling_fixture.configured_policy:configured"
                ),
                "runtime.configured": (
                    "kora_tooling_fixture.configured_runtime:configured"
                ),
                "harness.launching": (
                    "kora_tooling_fixture.launching_harness:launching"
                ),
                "harness.configured": (
                    "kora_tooling_fixture.configured_harness:configured"
                ),
                "vcs.configured": "kora_tooling_fixture.configured_vcs:configured",
                "artifact_storage.configured": (
                    "kora_tooling_fixture.configured_storage:configured"
                ),
                "artifact_type.configured": (
                    "kora_tooling_fixture.configured_artifact_type:configured"
                ),
            },
            {"socket": str(root)},
        )
        yield install_tooling(
            root, wheelhouse, fixture, conformance=True, postgres=True
        )
