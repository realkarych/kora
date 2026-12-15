import asyncio
import hashlib
import os
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, TypeVar

from kora.executor.digests import object_digest
from kora.executor.failures import ExecutorError
from kora.ir.config import NodeLimits
from kora.ir.cost import PriceRevision
from kora.ir.json import JsonObject, JsonObjectField
from kora.plugins.harness.fake import CallScope, FakeHarness
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.channel import delivery_error
from kora.plugins.runtime.local.runtime import (
    LocalRuntime,
    LocalRuntimeConfiguration,
    expired,
)
from kora.plugins.vcs.git import GitVcs
from kora.plugins.vcs.git.plans import seed_plan
from kora.plugins.vcs.git.seed_objects import OpenSource, SeedPins
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import duration_ns
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import AgentExecution, SessionInputs, prompt_digest
from kora.protocols.identity import Handle
from kora.protocols.runtime import CheckoutSource, TransferItem, Workload
from kora.protocols.vcs import WorkspaceRef
from kora.runner.identity import NativeIdentityReader
from kora.runner.registry import refusal
from kora.testing.script import FakeScript
from kora.testing.seed_checkout import (
    SeedCheckout,
    SeedSourceObserver,
)
from kora.testing.seed_repository import create_seed_repository

T = TypeVar("T")
TESTING_PROMPT: Final[str] = "run the script"
TESTING_PRICE_TABLE: Final[PriceRevision] = PriceRevision(
    id="testing-prices",
    namespace_id=None,
    effective_from=datetime(2026, 1, 1, tzinfo=UTC),
    version=1,
    normalization_version=1,
    prices={},
)


def testing_runner_command() -> tuple[str, ...]:
    return (sys.executable, "-I", "-m", "kora.testing.runner")


async def script_chunks(buffer: bytes) -> AsyncGenerator[bytes]:
    for offset in range(0, len(buffer), 65_536):
        yield buffer[offset : offset + 65_536]


def script_item(buffer: bytes) -> TransferItem:
    return TransferItem(
        kind="script",
        name="script.json",
        size=len(buffer),
        sha256="sha256:" + hashlib.sha256(buffer).hexdigest(),
    )


async def unless_busy(operation: Callable[[], Awaitable[T]]) -> T:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 60
    while True:
        try:
            return await operation()
        except KoraProtocolError as error:
            if error.code != "workload_busy" or loop.time() >= deadline:
                raise
        ready = loop.create_future()
        loop.call_soon(ready.set_result, None)
        await ready


class TestingLocal:
    def __init__(
        self,
        runtime: LocalRuntime,
        provider: GitVcs,
        root: Path,
        remote: Path,
        seed_checkout: SeedCheckout,
        retained: ExitStack,
        pins: SeedPins,
        opened: OpenSource,
        ctx: ProtocolContext,
    ) -> None:
        self.runtime = runtime
        self.provider = provider
        self.root = root
        self.remote = remote
        self.commit = seed_checkout.object_ids[0]
        self.ctx = ctx
        self.seed_checkout = seed_checkout
        self._retained = retained
        self._pins = pins
        self._opened = opened
        self._preparation: asyncio.Task[object] | None = None
        self._unresolved = False
        self._closing = False
        self._seed_domain = runtime.execution_domain_id
        self._seed_provider = provider
        self._seed_tools = provider.git_tools
        self._seed_remote = provider.remotes["local"]
        self._seed_binding = self._seed_remote.configuration
        self._close_task: asyncio.Task[None] | None = None

    @classmethod
    async def open(
        cls,
        root: Path,
        sockets: Path,
        ctx: ProtocolContext,
    ) -> "TestingLocal":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as held:
            original_root = BoundCheckout.capture(root)
            held.callback(original_root.close)
            original_remote = original_root.create_child(root / "repository.git")
            held.callback(original_remote.close)
            local = await cls._open_owned(original_root, original_remote, sockets, ctx)
            held.pop_all()
            return local

    @classmethod
    async def _open_owned(
        cls,
        original_root: BoundCheckout,
        original_remote: BoundCheckout,
        sockets: Path,
        ctx: ProtocolContext,
    ) -> "TestingLocal":
        root = original_root.path
        remote = original_remote.path
        home = root / "home"
        provider, seed_checkout = create_seed_repository(
            original_root, original_remote, ctx.clock
        )
        (root / "state").mkdir(mode=0o700)
        with ExitStack() as held:
            pins, opened = seed_checkout.retain(held)
            runtime = await LocalRuntime.open(
                LocalRuntimeConfiguration(state_root=str(root / "state")),
                ctx,
                environment={},
                home=lambda: home,
                socket_directory=sockets,
                runner=testing_runner_command(),
            )
            return cls(
                runtime,
                provider,
                root,
                remote,
                seed_checkout,
                held.pop_all(),
                pins,
                opened,
                ctx,
            )

    def _seed_binding_current(self) -> bool:
        if self._closing:
            return False
        source = self.seed_checkout.source
        remote = self.provider.remotes.get("local")
        identity = source.anchor.identity
        return (
            not self._unresolved
            and self.runtime.execution_domain_id == self._seed_domain
            and self.root == self._pins.source.parent
            and source.path == self._pins.source
            and self.provider is self._seed_provider
            and self.provider.git_tools == self._seed_tools
            and self._seed_tools.git == self.seed_checkout.git
            and remote is not None
            and remote is self._seed_remote
            and remote.configuration == self._seed_binding
            and remote.path == str(self.remote) == str(source.path)
            and (remote.pin.device, remote.pin.inode)
            == (identity.device, identity.inode)
            and self.commit == self.seed_checkout.object_ids[0]
        )

    @asynccontextmanager
    async def exact_seed_checkout(
        self, candidate: Path, *, observe_source: SeedSourceObserver | None = None
    ) -> AsyncGenerator[BoundCheckout]:
        async with self.seed_checkout.prepare(
            candidate, self._seed_binding_current, observe_source
        ) as checkout:
            yield checkout

    def _check_seed(self) -> None:
        if self._closing:
            raise refusal("runtime_closed")
        if self._unresolved:
            raise delivery_error("workload_busy")
        if expired(self.ctx.deadline, self.ctx.clock.now()):
            raise refusal("deadline_expired")
        self.seed_checkout.require_plan_source(
            self._pins, self._opened, self._seed_binding_current
        )

    @contextmanager
    def hold_seed(self) -> Generator[None]:
        self._check_seed()
        owner = asyncio.current_task()
        if owner is None or owner.cancelling() or self._preparation is not None:
            raise delivery_error("workload_busy")
        self._preparation = owner
        try:
            yield
            self._check_seed()
        except ExecutorError as error:
            if error.code == "step_outcome_unknown":
                self._unresolved = True
            raise
        finally:
            self._preparation = None

    async def workload(
        self,
        attempt_id: str,
        source: FakeScript | None = None,
        harness: str = "claude",
    ) -> Workload:
        self._check_seed()
        workspace = await self.runtime.workspace_target(attempt_id, self.ctx)
        self._check_seed()
        remote = self.provider.remote("local", self.ctx)
        checkout = seed_plan(self.provider.settings(remote), self._pins)
        self.ctx.logger.emit(self.provider.events.planned, kind="checkout")
        identity = NativeIdentityReader().read(os.getpid()).process
        if identity is None:
            raise KoraProtocolError(
                "testing_identity_unavailable",
                "process identity unavailable",
                False,
                {},
            )
        execution = AgentExecution.model_validate(
            {
                "harness": harness,
                "node_path": "graph.node",
                "runtime_attempt": 1,
                "policy_layers": {
                    "namespace": {"allow": [], "deny": []},
                    "node": {"allow": [], "deny": []},
                },
                "output_format": False,
            }
        )
        request: JsonObject = execution.model_dump(mode="json")
        config: JsonObject = {
            "harness": harness,
            "prompt": TESTING_PROMPT,
            "workspace": {"repo": "local"},
        }
        spec = None
        if source is not None:
            scope = CallScope(
                harness=harness,
                workspace=WorkspaceRef(
                    attempt_id=attempt_id,
                    root=workspace.root,
                    repo="local",
                    commit=self.commit,
                    base_commit=self.commit,
                    branch="kora-attempt",
                ),
                node_path=execution.node_path,
                layers=execution.layers(),
                protected_paths=(),
                output_format=False,
            )
            spec = FakeHarness(source.listed(), scope, self.ctx).build_session_spec(
                config,
                workspace,
                None,
                inputs=SessionInputs(
                    prompt=TESTING_PROMPT,
                    prompt_digest=prompt_digest(TESTING_PROMPT),
                    price_table_id=TESTING_PRICE_TABLE.id,
                    price_table=TESTING_PRICE_TABLE,
                    limits=NodeLimits(),
                ),
            )
        else:
            request = {"node": "graph.command"}
            config = {
                "cmd": [
                    sys.executable,
                    "-I",
                    "-c",
                    "from pathlib import Path; "
                    "assert Path('seed.txt').read_text() == 'testing composition\\n'",
                ],
                "workspace": {"repo": "local"},
            }
        return Workload(
            attempt_id=attempt_id,
            execution_domain_id=self.runtime.execution_domain_id,
            dispatcher_id="testing-dispatcher",
            dispatcher_process=identity.identity,
            execution_request=JsonObjectField(request),
            execution_request_digest=object_digest(request),
            kind="agent" if source is not None else "command",
            resolved_config=JsonObjectField(config),
            workspace=workspace,
            checkout=checkout,
            publish=None,
            plan_executor="runner",
            env={},
            secret_refs={},
            harness_credentials={},
            artifact_inputs={},
            resources=(),
            limits=JsonObjectField(
                {
                    "stall_after_us": str(
                        duration_ns(self.runtime.capabilities().default_stall_after)
                        // 1000
                    )
                }
                if source is not None
                else {}
            ),
            deadline=None,
            session_spec=spec,
            checkout_request=CheckoutSource(
                repo="local",
                rev=self.commit,
                pinned=None,
                branch="kora-attempt",
                protected_paths=(),
            ),
        )

    async def run_agent(self, attempt_id: str, source: FakeScript) -> Handle:
        buffer = source.serialise()
        work = await self.workload(attempt_id, source)
        handle = await self.runtime.submit(work, self.ctx)
        await self.runtime.transfer_in(
            handle, script_item(buffer), script_chunks(buffer), self.ctx
        )
        await unless_busy(lambda: self.runtime.start(handle, self.ctx))
        return handle

    async def run_command(self, attempt_id: str) -> Handle:
        work = await self.workload(attempt_id)
        handle = await self.runtime.submit(work, self.ctx)
        await unless_busy(lambda: self.runtime.start(handle, self.ctx))
        return handle

    async def close(self) -> None:
        self._closing = True
        owner = self._preparation
        if owner is not None or self._unresolved:
            if (
                owner is not None
                and owner is not asyncio.current_task()
                and not owner.cancelling()
            ):
                owner.cancel()
            raise KoraProtocolError(
                "testing_seed_cleanup_unresolved", "seed still retained", False, {}
            )
        task = self._close_task
        if task is None or (
            task.done() and (task.cancelled() or task.exception() is not None)
        ):
            task = asyncio.create_task(self._close_owned())
            self._close_task = task
        await asyncio.shield(task)

    async def _close_owned(self) -> None:
        await self.runtime.close()
        await self.seed_checkout.close()
        try:
            self._retained.close()
        except OSError:
            self._unresolved = True
            raise KoraProtocolError(
                "testing_seed_cleanup_unresolved", "seed close failed", False, {}
            ) from None
