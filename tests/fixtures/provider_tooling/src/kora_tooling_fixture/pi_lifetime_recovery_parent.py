import os
import signal
from typing import ClassVar

from kora.conformance.command import ConformanceCommand
from kora.conformance.lifetime import ParentLifetime, ResourceRecord

from .pi_lifetime_parent import main


class InterruptedSettlementParent(ParentLifetime):
    async def _persist_pi_settlement(
        self, runtime: ResourceRecord, scope: tuple[ResourceRecord, ...], deadline: int
    ) -> None:
        await super()._persist_pi_settlement(runtime, scope, deadline)
        assert all(record.member_capacity > 0 for record in scope)
        os.kill(os.getpid(), signal.SIGKILL)


class InterruptedSettlementCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = InterruptedSettlementParent


class BeforeSettlementParent(ParentLifetime):
    async def _persist_pi_settlement(
        self, runtime: ResourceRecord, scope: tuple[ResourceRecord, ...], deadline: int
    ) -> None:
        assert all(record.member_capacity > 0 for record in scope)
        os.kill(os.getpid(), signal.SIGKILL)


class BeforeSettlementCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = BeforeSettlementParent


class HeldRecoveryCommand(ConformanceCommand):
    _staged_recovery: ClassVar[bool] = True


class GuardedSettlementCommand(InterruptedSettlementCommand):
    _staged_recovery: ClassVar[bool] = True


if __name__ == "__main__":
    raise SystemExit(main(GuardedSettlementCommand))
