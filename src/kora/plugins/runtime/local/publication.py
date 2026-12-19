import asyncio
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from kora.executor.authorization import PinnedPublication
from kora.executor.entry import (
    Destinations,
    Executor,
    ExecutorSettings,
    PreparedResult,
    PreparedRevision,
    PublishOutcome,
    PublishPermit,
    ReadsHeads,
    RemoteState,
    RevisionSink,
)
from kora.executor.failures import ExecutorError, Phase
from kora.executor.files import opened, remove_private_directory
from kora.executor.launcher import StepLauncher
from kora.executor.scan import InspectionSources
from kora.executor.steps import Areas
from kora.observability import CATALOG, ComponentLogger, EventSpec, FieldKind, Level
from kora.protocols.common import ProtocolContext
from kora.protocols.identity import GrantBinding
from kora.protocols.runtime import PublicationAuthorization
from kora.protocols.secret_value import SecretValue
from kora.protocols.time import Clock
from kora.protocols.vcs import PublicationInput, PublishPlan, WorkspaceRef

COMPONENT: Final[str] = CATALOG.register_component("runtime.local.publication")
PUBLICATION: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.publication",
        COMPONENT,
        Level.INFO,
        "the local runtime handled a publication phase",
        {
            "phase": FieldKind.STRING,
            "outcome": FieldKind.STRING,
            "waited_ms": FieldKind.INTEGER,
        },
    )
)


class PublicationState(StrEnum):
    """Lifecycle states of a local publication attempt."""

    IDLE = "idle"
    PREPARING = "preparing"
    PREPARED = "prepared"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"
    RECONCILED = "reconciled"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PublicationRefused(Exception):
    """Raised when local publication fails closed before invoking a remote step."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PublicationServices:
    """Explicitly injected executor dependencies for local publication."""

    tools: Mapping[str, str]
    destinations: Destinations
    sources: InspectionSources
    heads: ReadsHeads
    settings: ExecutorSettings | None = None

    def executor(self, launcher: StepLauncher) -> Executor:
        """Build an Executor bound to the injected publication services."""
        return Executor(
            self.tools,
            launcher,
            self.destinations,
            self.sources,
            self.heads,
            self.settings,
        )


class _TrackingSink:
    def __init__(self, delegate: RevisionSink, on_prepared: list[Path]) -> None:
        self._delegate = delegate
        self._on_prepared = on_prepared

    async def keep(self, revision: PreparedRevision) -> None:
        self._on_prepared.append(Path(revision.location))
        await self._delegate.keep(revision)


class LocalPublication:
    """Owns post-session export, sealing, inspection, publishing, and cleanup."""

    def __init__(
        self,
        services: PublicationServices,
        launcher: StepLauncher,
        clock: Clock,
        log: ComponentLogger,
    ) -> None:
        self._executor = services.executor(launcher)
        self._clock = clock
        self._log = log
        self._state = PublicationState.IDLE
        self._publication_root: Path | None = None
        self._sealed: PublicationInput | None = None
        self._sealed_path: Path | None = None
        self._prepared_path: Path | None = None
        self._prepared: PreparedResult | None = None
        self._outcome: PublishOutcome | None = None
        self._reconciled: RemoteState | None = None

    @property
    def state(self) -> PublicationState:
        """Return the current publication lifecycle state."""
        return self._state

    @property
    def sealed(self) -> PublicationInput | None:
        """Return the sealed publication input, if created."""
        return self._sealed

    @property
    def prepared(self) -> PreparedResult | None:
        """Return the inspected prepared publication, if created."""
        return self._prepared

    @property
    def outcome(self) -> PublishOutcome | None:
        """Return the most recent publish outcome, if any."""
        return self._outcome

    @property
    def reconciled(self) -> RemoteState | None:
        """Return the most recent reconciled remote state, if any."""
        return self._reconciled

    @property
    def retained_for_reconciliation(self) -> bool:
        """Report whether transient state is retained for reconciliation."""
        return self._state is PublicationState.UNKNOWN and (
            self._prepared_path is not None or self._sealed_path is not None
        )

    async def prepare(
        self,
        plan: PublishPlan,
        workspace: WorkspaceRef,
        pinned: PinnedPublication,
        areas: Areas,
        sink: RevisionSink,
        ctx: ProtocolContext,
        *,
        secrets: Sequence[SecretValue] = (),
        protected_paths: tuple[str, ...] = (),
        persisted: PreparedRevision | None = None,
    ) -> PreparedResult:
        """Run export, seal, and prepare_and_inspect for a completed workspace."""
        started = self._clock.monotonic_ns()
        if self._state is not PublicationState.IDLE:
            self._emit(Phase.EXPORT, "refused", started)
            raise PublicationRefused("publication_busy")
        if (
            areas.candidate is None
            or areas.control is None
            or areas.publication is None
        ):
            self._emit(Phase.EXPORT, "refused", started)
            raise PublicationRefused("area_missing")
        if plan.repo != workspace.repo or pinned.attempt_id != workspace.attempt_id:
            self._emit(Phase.EXPORT, "refused", started)
            raise PublicationRefused("workload_conflict")
        if workspace.base_commit != workspace.commit:
            self._emit(Phase.EXPORT, "refused", started)
            raise PublicationRefused("workspace_base_differs")
        self._state = PublicationState.PREPARING
        self._publication_root = areas.publication
        tracked: list[Path] = []
        try:
            exported = await self._executor.export(plan, workspace, areas, ctx)
            sealed = await self._executor.seal(exported, workspace, areas, ctx)
            self._sealed = sealed
            self._sealed_path = Path(sealed.location)
            result = await self._executor.prepare_and_inspect(
                plan,
                sealed,
                workspace,
                pinned,
                areas,
                secrets,
                protected_paths,
                _TrackingSink(sink, tracked),
                ctx,
                persisted=persisted,
            )
            if tracked:
                self._prepared_path = tracked[-1]
            self._prepared = result
            self._state = PublicationState.PREPARED
            self._emit(Phase.INSPECT, "prepared", started)
            return result
        except asyncio.CancelledError:
            if tracked:
                self._prepared_path = tracked[-1]
            self._state = PublicationState.CANCELLED
            self._remove_tracked()
            self._emit(Phase.INSPECT, "cancelled", started)
            raise
        except ExecutorError as error:
            if tracked:
                self._prepared_path = tracked[-1]
            if error.code == "step_outcome_unknown":
                self._state = PublicationState.UNKNOWN
                self._emit(error.phase, "unknown", started)
            else:
                self._state = PublicationState.FAILED
                await self.cleanup()
                self._emit(error.phase, "failed", started)
            raise
        finally:
            if self._state is PublicationState.PREPARING:
                if tracked:
                    self._prepared_path = tracked[-1]
                self._state = PublicationState.FAILED
                self._remove_tracked()
                self._emit(Phase.INSPECT, "failed", started)

    async def publish(
        self,
        prepared: PreparedResult,
        plan: PublishPlan,
        authorization: PublicationAuthorization | None,
        grant: GrantBinding | None,
        permit: PublishPermit | None,
        ctx: ProtocolContext,
    ) -> PublishOutcome:
        """Publish an inspected revision with matching post-inspection authorization."""
        started = self._clock.monotonic_ns()
        if self._state in (PublicationState.PREPARING, PublicationState.PUBLISHING):
            self._emit(Phase.PUBLISH, "refused", started)
            raise PublicationRefused("publication_busy")
        if self._state is not PublicationState.PREPARED:
            self._emit(Phase.PUBLISH, "refused", started)
            raise PublicationRefused("publication_not_prepared")
        if self._prepared is None or prepared != self._prepared:
            self._emit(Phase.PUBLISH, "refused", started)
            raise PublicationRefused("workload_conflict")
        if authorization is None or grant is None or permit is None:
            self._emit(Phase.PUBLISH, "unauthorized", started)
            raise PublicationRefused("publish_unauthorized")
        if permit.operation_id != prepared.publication.operation_id:
            self._emit(Phase.PUBLISH, "unauthorized", started)
            raise PublicationRefused("publish_permit_mismatch")
        previous = self._state
        self._state = PublicationState.PUBLISHING
        try:
            outcome = await self._executor.publish(
                prepared,
                plan,
                authorization,
                grant,
                permit,
                ctx,
            )
            if outcome.state in ("pushed", "equal") and outcome.ref is None:
                self._state = PublicationState.UNKNOWN
                self._emit(Phase.PUBLISH, "unknown", started)
                raise PublicationRefused("publication_ref_missing")
            self._outcome = outcome
            if outcome.state in ("pushed", "equal"):
                self._state = PublicationState.PUBLISHED
            elif outcome.state == "conflict":
                self._state = PublicationState.CONFLICT
            else:
                self._state = PublicationState.UNKNOWN
            self._emit(Phase.PUBLISH, outcome.state, started)
            return outcome
        except asyncio.CancelledError:
            self._state = PublicationState.UNKNOWN
            self._emit(Phase.PUBLISH, "unknown", started)
            raise
        except ExecutorError:
            self._state = previous
            self._emit(Phase.PUBLISH, "refused", started)
            raise
        finally:
            if self._state is PublicationState.PUBLISHING:
                self._state = PublicationState.UNKNOWN
                self._emit(Phase.PUBLISH, "unknown", started)

    async def reconcile(
        self, prepared: PreparedResult, ctx: ProtocolContext
    ) -> RemoteState:
        """Query the remote head to settle an unknown publication outcome."""
        started = self._clock.monotonic_ns()
        if self._state in (PublicationState.PREPARING, PublicationState.PUBLISHING):
            self._emit(Phase.RECONCILE, "refused", started)
            raise PublicationRefused("publication_busy")
        if self._prepared is not None and prepared != self._prepared:
            self._emit(Phase.RECONCILE, "refused", started)
            raise PublicationRefused("workload_conflict")
        try:
            state = await self._executor.reconcile(prepared, ctx)
        except ExecutorError:
            self._emit(Phase.RECONCILE, "refused", started)
            raise
        self._reconciled = state
        if state is RemoteState.UNREACHABLE:
            self._state = PublicationState.UNKNOWN
        else:
            self._state = PublicationState.RECONCILED
        self._emit(Phase.RECONCILE, state.value, started)
        return state

    async def cleanup(self, *, discard_unknown: bool = False) -> bool:
        """Release transient prepared and sealed directories in deterministic order."""
        if self._state in (PublicationState.PREPARING, PublicationState.PUBLISHING):
            self._emit("cleanup", "refused", self._clock.monotonic_ns())
            raise PublicationRefused("publication_busy")
        if self._state is PublicationState.UNKNOWN and not discard_unknown:
            return False
        return await asyncio.to_thread(self._remove_tracked)

    def _remove_tracked(self) -> bool:
        root = self._publication_root
        if root is None:
            return True
        removed = True
        if self._prepared_path is not None:
            prepared = self._prepared_path
            self._prepared_path = None
            removed = self._remove_child(root, prepared) and removed
        if self._sealed_path is not None:
            sealed = self._sealed_path
            self._sealed_path = None
            removed = self._remove_child(root, sealed) and removed
        return removed

    def _remove_child(self, root: Path, path: Path) -> bool:
        started = self._clock.monotonic_ns()
        if path.parent != root or path.name in ("", ".", ".."):
            self._emit("cleanup", "refused", started)
            return False
        try:
            with opened(root) as directory:
                entry = os.lstat(path.name, dir_fd=directory)
                if not stat.S_ISDIR(entry.st_mode):
                    self._emit("cleanup", "refused", started)
                    return False
            remove_private_directory(path)
        except FileNotFoundError:
            return True
        except OSError:
            self._emit("cleanup", "failed", started)
            return False
        return True

    def _emit(self, phase: Phase | str, outcome: str, started: int) -> None:
        waited = max(0, (self._clock.monotonic_ns() - started) // 1_000_000)
        level = (
            Level.INFO
            if outcome in ("prepared", "pushed", "equal", "absent", "different")
            else Level.WARNING
        )
        phase_name = phase.value if isinstance(phase, Phase) else phase
        self._log.emit_at(
            level,
            PUBLICATION,
            phase=phase_name,
            outcome=outcome,
            waited_ms=waited,
        )
