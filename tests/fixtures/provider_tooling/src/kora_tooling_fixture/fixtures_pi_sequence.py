from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest

from kora.conformance.harness import HarnessCase, HarnessCaseContext
from kora.plugins.runtime.local.pi_read_stage import PI_TEXT_ATTEMPTS
from kora.protocols.common import ProtocolContext

from .fixtures_pi_lifetime import run_case
from .launching_context import ContextOwner
from .launching_harness import Adapter


class PiSequenceContext(ContextOwner):
    def __init__(self) -> None:
        super().__init__()
        self.slot = 0
        self.reported = True

    @asynccontextmanager
    async def context(
        self, case: HarnessCase, protocol: ProtocolContext
    ) -> AsyncGenerator[HarnessCaseContext]:
        if self.slot < len(PI_TEXT_ATTEMPTS):
            assert case is HarnessCase.NO_USAGE
            assert self.lifetime is not None
            assert self.feedback is not None
            attempt = PI_TEXT_ATTEMPTS[0 if self.mode == "repeat" else self.slot]
            self.slot += 1
            await run_case(
                self, self.lifetime, self.feedback, protocol, attempt=attempt
            )
        async with super().context(case, protocol) as context:
            yield context


@pytest.fixture
def kora_conformance_adapter() -> Adapter:
    return Adapter(PiSequenceContext())
