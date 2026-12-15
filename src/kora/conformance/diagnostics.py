import signal
from dataclasses import dataclass
from enum import StrEnum

from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    current_diagnostics,
)
from kora.protocols.lifetime import InvocationId, LifetimeReason, Revision
from kora.protocols.time import Clock

COMPONENT: str = CATALOG.register_component("conformance.lifetime")
EVENTS: dict[str, EventSpec] = {
    name: CATALOG.register(
        EventSpec(
            f"conformance.lifetime.{name}",
            COMPONENT,
            level,
            message,
            {
                "invocation_id": FieldKind.STRING,
                "reason": FieldKind.STRING,
                "resources": FieldKind.INTEGER,
            },
        )
    )
    for name, level, message in (
        ("started", Level.DEBUG, "local resource ownership started"),
        ("activated", Level.DEBUG, "local resource activated"),
        ("closed", Level.DEBUG, "local resource ownership closed"),
        ("cancelled", Level.DEBUG, "local resource ownership cancelled"),
        ("recovery", Level.DEBUG, "local resource recovery started"),
        ("refused", Level.WARNING, "local resource operation refused"),
        ("escalated", Level.WARNING, "local resource cleanup escalated"),
        ("unknown", Level.WARNING, "local resource closure remains unknown"),
    )
}


FINAL_REMOVAL_UNKNOWN: EventSpec = CATALOG.register(
    EventSpec(
        "conformance.lifetime.final_removal_unknown",
        COMPONENT,
        Level.DEBUG,
        "invocation root removal remains unconfirmed",
        {
            "invocation_id": FieldKind.STRING,
            "revision": FieldKind.INTEGER,
            "requested": FieldKind.BOOLEAN,
            "reply": FieldKind.STRING,
            "reap": FieldKind.STRING,
            "release": FieldKind.STRING,
            "helper_exit": FieldKind.STRING,
            "owner_signal_sent": FieldKind.BOOLEAN,
        },
    )
)


class RemovalPhase(StrEnum):
    UNCONFIRMED = "unconfirmed"
    BEFORE = "before_cutoff"
    LATE = "at_or_after_cutoff"
    REFUSED_BEFORE = "refused_before_cutoff"
    REFUSED_LATE = "refused_at_or_after_cutoff"
    NONZERO_BEFORE = "nonzero_before_cutoff"
    NONZERO_LATE = "nonzero_at_or_after_cutoff"


class HelperExit(StrEnum):
    NONZERO_EXIT = "nonzero_exit"
    TERM = "term"
    KILL = "kill"
    OTHER_SIGNAL = "other_signal"


@dataclass
class FinalRemovalObservation:
    clock: Clock
    deadline: int
    reply: RemovalPhase = RemovalPhase.UNCONFIRMED
    reap: RemovalPhase = RemovalPhase.UNCONFIRMED
    release: RemovalPhase = RemovalPhase.UNCONFIRMED
    helper_exit: HelperExit | None = None
    owner_signal_sent: bool = False

    def observed(self, before: RemovalPhase, late: RemovalPhase) -> RemovalPhase:
        return before if self.clock.monotonic_ns() < self.deadline else late

    def record_reply(self, reason: LifetimeReason) -> None:
        if reason is not LifetimeReason.COMPLETE:
            self.reply = self.observed(
                RemovalPhase.REFUSED_BEFORE, RemovalPhase.REFUSED_LATE
            )
        else:
            self.reply = self.observed(RemovalPhase.BEFORE, RemovalPhase.LATE)

    def record_reap(self, returncode: int) -> None:
        if returncode == 0:
            self.reap = self.observed(RemovalPhase.BEFORE, RemovalPhase.LATE)
        else:
            self.reap = self.observed(
                RemovalPhase.NONZERO_BEFORE, RemovalPhase.NONZERO_LATE
            )
            if returncode > 0:
                self.helper_exit = HelperExit.NONZERO_EXIT
            elif returncode == -signal.SIGTERM:
                self.helper_exit = HelperExit.TERM
            elif returncode == -signal.SIGKILL:
                self.helper_exit = HelperExit.KILL
            else:
                self.helper_exit = HelperExit.OTHER_SIGNAL

    def record_release(self) -> None:
        self.release = self.observed(RemovalPhase.BEFORE, RemovalPhase.LATE)


class LifetimeDiagnostics:
    def __init__(self, invocation_id: InvocationId) -> None:
        self.invocation_id = invocation_id
        diagnostics = current_diagnostics()
        self.logger: ComponentLogger | None = (
            None if diagnostics is None else diagnostics.logger(COMPONENT)
        )

    def emit(self, event: str, reason: LifetimeReason, resources: int) -> None:
        if self.logger is not None:
            self.logger.emit(
                EVENTS[event],
                invocation_id=self.invocation_id,
                reason=reason.value,
                resources=resources,
            )

    def observe_final_removal(
        self, clock: Clock, deadline: int
    ) -> FinalRemovalObservation | None:
        if self.logger is None or not self.logger.is_enabled(Level.DEBUG):
            return None
        return FinalRemovalObservation(clock, deadline)

    def final_removal_unknown(
        self,
        revision: Revision,
        requested: bool,
        observation: FinalRemovalObservation | None,
    ) -> None:
        if self.logger is not None and self.logger.is_enabled(Level.DEBUG):
            exit_fields: dict[str, str | bool] = {}
            if observation is not None and observation.helper_exit is not None:
                exit_fields = {
                    "helper_exit": observation.helper_exit.value,
                    "owner_signal_sent": observation.owner_signal_sent,
                }
            self.logger.emit(
                FINAL_REMOVAL_UNKNOWN,
                invocation_id=self.invocation_id,
                revision=revision,
                requested=requested,
                reply=RemovalPhase.UNCONFIRMED.value
                if observation is None
                else observation.reply.value,
                reap=RemovalPhase.UNCONFIRMED.value
                if observation is None
                else observation.reap.value,
                release=RemovalPhase.UNCONFIRMED.value
                if observation is None
                else observation.release.value,
                **exit_fields,
            )
