import asyncio
import threading
from typing import Final

from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.time import Clock
from kora.runner.native_io import NativeExecutor, NativeIOUnresolved, observed
from kora.standalone._agent_files import (
    AgentFiles,
    FileComparison,
    InstallationRefused,
    PackageMember,
    Reason,
)

__all__ = [
    "AgentFiles",
    "AgentInstallation",
    "InstallationRefused",
    "PackageMember",
    "Reason",
]

COMPONENT: Final = CATALOG.register_component("standalone.agent_installation")
REFUSED: Final = CATALOG.register(
    EventSpec(
        "standalone.agent_installation.refused",
        COMPONENT,
        Level.WARNING,
        "installed agent admission refused",
        {
            "reason": FieldKind.STRING,
            "checked_files": FieldKind.INTEGER,
            "checked_bytes": FieldKind.INTEGER,
        },
    )
)
VERIFICATION_NS: Final = 10_000_000_000


def release_status(files: AgentFiles) -> Reason:
    required = {
        "kora/plugins/harness/claude/personal.py",
        "kora/plugins/harness/claude/personal_stream.py",
        "kora/plugins/harness/codex/personal.py",
        "kora/plugins/harness/codex/chatgpt.py",
        "kora/plugins/harness/pi/personal.py",
        "kora/plugins/harness/pi/personal_stream.py",
        "kora/ir/agent_workspace.py",
        "kora/plugins/harness/workspace.py",
        "kora/standalone/agent_installation.py",
    }
    if not required <= {member.path for member in files.members}:
        return Reason.RELEASE
    return Reason.VERIFIED


class AgentInstallation:
    def __init__(self, clock: Clock, diagnostics: ProcessDiagnostics) -> None:
        self._clock = clock
        self._logger = diagnostics.logger(COMPONENT)
        self._stop = threading.Event()
        self._reason = Reason.UNCHECKED
        self._active: asyncio.Task[Reason] | None = None
        self._unjoined: NativeExecutor | None = None

    def require_live(self) -> None:
        if self._reason != Reason.VERIFIED or self._stop.is_set():
            raise InstallationRefused(self._reason)

    def _settle(self, reason: Reason) -> Reason:
        if self._reason != Reason.UNSETTLED:
            self._reason = reason
        if self._reason == Reason.UNSETTLED:
            self._stop.set()
        return self._reason

    def _emit(self, reason: Reason, work: FileComparison | None = None) -> None:
        self._logger.emit(
            REFUSED,
            reason=reason.value,
            checked_files=work.checked_files if work else 0,
            checked_bytes=work.checked_bytes if work else 0,
        )

    async def verify(self, files: AgentFiles | None) -> None:
        if self._active is not None or self._stop.is_set():
            self._emit(self._reason)
            raise InstallationRefused(self._reason)
        if files is None:
            self._reason = Reason.REFERENCE
            self._emit(self._reason)
            raise InstallationRefused(self._reason)
        work = FileComparison(
            self._clock, self._clock.monotonic_ns() + VERIFICATION_NS, self._stop
        )
        self._active = asyncio.create_task(self._verify_files(work, files))
        self._reason = Reason.BUSY
        outcome = Reason.UNSETTLED
        try:
            result = await asyncio.shield(self._active)
            outcome = Reason.STOPPED if self._stop.is_set() else result
        except asyncio.CancelledError:
            self._stop.set()
            await observed(self._active)
            outcome = Reason.CANCELLED
            raise
        finally:
            settled = self._settle(outcome)
            self._active = None
            if settled != Reason.VERIFIED:
                self._emit(settled, work if self._unjoined is None else None)
        self.require_live()

    async def _close_native(self, native: NativeExecutor) -> None:
        try:
            await native.close()
        except (RuntimeError, MemoryError):
            raise InstallationRefused(Reason.UNSETTLED) from None
        finally:
            if not native.joined:
                self._unjoined = native
                self._settle(Reason.UNSETTLED)
                native.executor.shutdown(wait=False)

    async def _verify_files(self, work: FileComparison, files: AgentFiles) -> Reason:
        native = NativeExecutor(workers=1, admitted=1)
        try:
            try:
                await native.run_nowait(
                    lambda: work.compare(files),
                    after_uncertain_submission=work.stop.set,
                )
            finally:
                await self._close_native(native)
            work.check()
        except InstallationRefused as error:
            return error.reason
        except UnicodeError:
            return Reason.LOCATION
        except NativeIOUnresolved:
            return Reason.UNSETTLED
        finally:
            if work.close_failed or native.unresolved:
                self._settle(Reason.UNSETTLED)
        return release_status(files)

    async def close(self) -> None:
        self._stop.set()
        cancelled = self._active is not None and await observed(self._active)
        if self._reason == Reason.UNSETTLED:
            self.require_live()
        self._settle(Reason.STOPPED)
        if cancelled:
            raise asyncio.CancelledError
