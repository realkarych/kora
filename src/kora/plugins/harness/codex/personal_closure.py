from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from kora.protocols.evidence import (
    ClosureEvidence,
    DispatcherClosure,
    DispatcherQuiescence,
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.history import GrantHistorySnapshot, record_bytes
from kora.protocols.identity import GrantBinding
from kora.protocols.lifetime import ProcessRegistration, new_operation_id
from kora.protocols.runtime import RuntimeStatus
from kora.runner.filesystem import (
    DirectoryAnchor,
    FilesystemError,
    open_created_directory,
    open_local_directory,
    read_private_file,
)
from kora.runner.processes import GatedProcess
from kora.runner.registry import (
    AttemptKey,
    FirstClosureRecord,
    FirstGrantRecord,
    no_runner_started,
    with_entry,
    write_atomically,
)


def _record(directory: DirectoryAnchor, name: str, data: bytes) -> None:
    if not write_atomically(directory, name, data, new_operation_id(), replace=False):
        raise FilesystemError("registry_conflict")


@dataclass(slots=True, repr=False, kw_only=True)
class CodexClosure(ABC):
    registry: Path
    grant: GrantBinding
    history: GrantHistorySnapshot
    attempt_id: str
    evidence: ClosureEvidence | None = field(default=None, init=False)
    _reserved: bool = field(default=False, init=False)
    _launch_requested: bool = field(default=False, init=False)
    _registration: ProcessRegistration | None = field(default=None, init=False)

    def _grant_record(self) -> bytes:
        return record_bytes(
            FirstGrantRecord(
                format="local-first-grant/1",
                snapshot=self.history,
                grant=self.grant,
            )
        )

    def reserve(self) -> None:
        key = AttemptKey(self.grant.execution_domain_id, self.attempt_id)
        if (
            self._reserved
            or not key.matches_history(self.history, self.grant)
            or self.grant.process is None
        ):
            raise FilesystemError("identity_mismatch")
        directory = open_created_directory(self.registry)
        try:
            _record(directory, f"{key.name}.first-grant.v1.json", self._grant_record())
        finally:
            directory.close()
        self._reserved = True

    def request_launch(self) -> None:
        if not self.awaiting_launch:
            raise FilesystemError("registry_conflict")
        self._launch_requested = True

    @property
    def awaiting_launch(self) -> bool:
        return self._reserved and not self._launch_requested and self.evidence is None

    def register(self, registration: ProcessRegistration) -> None:
        if (
            self._registration is not None
            or self.evidence is not None
            or not registration.process.leads_group
            or registration.process.pid != registration.process_group_id
            or registration.session_id != registration.process_group_id
        ):
            raise FilesystemError("identity_mismatch")
        if not self._reserved:
            self.reserve()
        if self.awaiting_launch:
            self.request_launch()
        key = AttemptKey(self.grant.execution_domain_id, self.attempt_id)
        directory = open_local_directory(self.registry)
        try:
            _record(
                directory, f"{key.name}.process.v1.json", record_bytes(registration)
            )
        finally:
            directory.close()
        self._registration = registration

    def not_started(self, now: datetime) -> None:
        if not self.awaiting_launch:
            raise FilesystemError("identity_mismatch")
        key = AttemptKey(self.grant.execution_domain_id, self.attempt_id)
        retired = no_runner_started(key, new_operation_id(), now)
        self._close(
            key, now, retired.receipt, f"{key.name}.json", with_entry(key, retired)
        )

    @abstractmethod
    def completion_scope(self, registration: ProcessRegistration) -> EvidenceScope: ...

    def settled(
        self,
        gate: GatedProcess,
        retirement_id: str | None,
        now: datetime,
    ) -> None:
        registration, code = gate.registration, gate.returncode
        if (
            registration is None
            or self._registration != registration
            or code is None
            or not gate.closed
            or gate.gate_close_failed
        ):
            raise FilesystemError("identity_mismatch")
        grant = self.grant
        key = AttemptKey(grant.execution_domain_id, self.attempt_id)
        name = f"{key.name}.exit.v1.json"
        status = RuntimeStatus(
            state="exited",
            exit_code=code,
            observed_at=now,
            phase="failed" if code else "complete",
        )
        scope = self.completion_scope(registration)
        runtime = (
            NormalCompletionQuiescence(
                kind="normal_completion",
                attempt_id=self.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                record_ref=f"registry:{name}",
                observed_at=now,
                scope=scope,
            )
            if retirement_id is None
            else TerminationReceipt(
                kind="termination",
                attempt_id=self.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                retirement_id=retirement_id,
                evidence_ref=f"registry:{name}",
                stopped_at=now,
                scope=scope,
            )
        )
        self._close(key, now, runtime, name, record_bytes(status))

    def _close(
        self,
        key: AttemptKey,
        now: datetime,
        runtime: NormalCompletionQuiescence | TerminationReceipt,
        name: str,
        payload: bytes,
    ) -> None:
        grant = self.grant
        leaf = f"{key.name}.first-closure.v1.json"
        ack = DispatcherClosure(
            quiescence=DispatcherQuiescence(
                attempt_id=self.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                dispatcher_id=grant.dispatcher_id,
                worker_incarnation_id=grant.incarnation_id,
                lease_generation=grant.lease_epoch,
                closed_at=now,
                evidence_ref=f"registry:{leaf}",
            ),
            provenance="registry_acknowledgement",
            process=None,
        )
        result = ClosureEvidence(runtime=runtime, dispatchers=(ack,), publication=None)
        record = FirstClosureRecord(format="local-first-closure/1", closure=ack)
        directory = open_local_directory(self.registry)
        try:
            originals = {"first-grant": self._grant_record()}
            if self._registration is not None:
                originals["process"] = record_bytes(self._registration)
            for suffix, data in originals.items():
                if (
                    read_private_file(
                        directory, f"{key.name}.{suffix}.v1.json", len(data)
                    )
                    != data
                ):
                    raise FilesystemError("identity_mismatch")
            _record(directory, name, payload)
            _record(directory, leaf, record_bytes(record))
        finally:
            directory.close()
        self.evidence = result


class PersonalClosure(CodexClosure):
    def completion_scope(self, registration: ProcessRegistration) -> EvidenceScope:
        return EvidenceScope.LEADER_GROUP
