import asyncio
import os
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from kora.protocols.evidence import EvidenceScope
from kora.protocols.history import GrantHistorySnapshot, record_bytes
from kora.protocols.identity import GrantBinding, ProcessIdentity
from kora.protocols.lifetime import ProcessRegistration
from kora.protocols.time import Clock
from kora.runner.filesystem import (
    FilesystemError,
    open_local_directory,
    read_private_file,
)
from kora.runner.identity import IdentityState, NativeIdentityReader, complete_identity
from kora.runner.processes import RecoveredProcess
from kora.runner.registry import AttemptKey, FirstGrantRecord
from kora.standalone.personal_harness import VERSIONS


def _exited(identities: NativeIdentityReader, previous: ProcessIdentity) -> bool:
    observation = identities.read(os.getpid())
    current = observation.process
    if (
        observation.state is not IdentityState.PRESENT
        or current is None
        or current.dead
        or not previous.leads_group
        or not complete_identity(previous)
        or previous.identity_key()[:3] != current.identity.identity_key()[:3]
        or current.identity == previous
    ):
        return False
    observed = identities.read(previous.pid)
    if observed.state is IdentityState.ABSENT:
        return observed.process is None
    other = observed.process
    return (
        observed.state is IdentityState.PRESENT
        and other is not None
        and other.identity.identity_key()[:4] == previous.identity_key()[:4]
        and (other.dead or other.identity.start_time != previous.start_time)
    )


def _registration(
    root: Path, history: GrantHistorySnapshot, grant: GrantBinding
) -> ProcessRegistration | None:
    key = AttemptKey(grant.execution_domain_id, history.attempt_id)
    expected = record_bytes(
        FirstGrantRecord(format="local-first-grant/1", snapshot=history, grant=grant)
    )
    found = False
    registration = None
    for harness in VERSIONS:
        try:
            directory = open_local_directory(root / f"{harness}-registry")
        except FileNotFoundError:
            continue
        with closing(directory):
            try:
                first = read_private_file(
                    directory, f"{key.name}.first-grant.v1.json", len(expected)
                )
            except FileNotFoundError:
                continue
            if found or first != expected:
                raise FilesystemError("identity_mismatch")
            found = True
            try:
                data = read_private_file(directory, f"{key.name}.process.v1.json", 4096)
            except FileNotFoundError:
                try:
                    read_private_file(directory, f"{key.name}.exit.v1.json", 4096)
                except FileNotFoundError:
                    continue
                raise FilesystemError("identity_mismatch") from None
            registration = ProcessRegistration.model_validate_json(data)
            if (
                registration.session_id != registration.process_group_id
                or record_bytes(registration) != data
            ):
                raise FilesystemError("identity_mismatch")
    if not found:
        raise FilesystemError("registry_unavailable")
    return registration


@dataclass(frozen=True, slots=True)
class PersonalRecovery:
    root: Path
    domain: str
    clock: Clock

    async def observe(
        self, history: GrantHistorySnapshot, grant: GrantBinding, launch_possible: bool
    ) -> EvidenceScope | None:
        if grant.execution_domain_id != self.domain or grant.process is None:
            return None
        identities = NativeIdentityReader()
        try:
            if not _exited(identities, grant.process):
                return None
            if not launch_possible:
                return EvidenceScope.NO_RUNNER_STARTED
            registration = await asyncio.to_thread(
                _registration, self.root, history, grant
            )
            if registration is None:
                return EvidenceScope.NO_RUNNER_STARTED
            process = RecoveredProcess(registration, self.clock, identities)
            try:
                if process.observe(self.clock.monotonic_ns() + 1_000_000_000).settled:
                    return EvidenceScope.LEADER_GROUP
            finally:
                process.dispose_observation()
        except (FilesystemError, OSError, ValidationError):
            return None
        return None
