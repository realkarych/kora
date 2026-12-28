import asyncio
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from kora.ir.agent_workspace import DEFAULT_OPTIONS, HarnessOptions
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import PersonalClosure, run_gated_chatgpt_turn
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.harness import EventSink
from kora.runner.identity import IdentityObservation
from kora.standalone.personal_service import PersonalService
from tests.cli.test_compile_command import compile_json
from tests.plugins.harness.codex.test_personal import server

GRAPH = """
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node
from pydantic import BaseModel

class Result(BaseModel):
    checked: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def targets() -> None:
    _check = node.agent(
        "check",
        harness=Harness.CODEX,
        prompt="Return the supplied target as the checked field.",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Result,
    )
"""


async def target_graph(storage_dir: Path) -> DeployRequest:
    source = storage_dir / "graph.py"
    source.write_text(GRAPH)
    compiled = await compile_json(source)
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    return DeployRequest(graph="targets", ir=OpaqueObject(ir), resources=())


class TargetService(PersonalService):
    def process_identity(self) -> IdentityObservation:
        actual = super().process_identity()
        assert actual.process is not None
        leader = actual.process.identity.model_copy(update={"leads_group": True})
        return replace(actual, process=replace(actual.process, identity=leader))


class TargetReplies:
    def __init__(
        self,
        storage_dir: Path,
        slots: int,
        bad_target: str | None = None,
        *,
        interrupt: bool = False,
    ) -> None:
        self.storage_dir = storage_dir
        self.slots = slots
        self.bad_target = bad_target
        self.interrupt = interrupt
        self.seconds = 0.0
        self.barrier = storage_dir / "started"
        self.barrier.mkdir()
        self.started: set[str] = set()
        self.interrupted: set[str] = set()

    async def turn(
        self,
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: EventSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
        worktree: AgentWorkspace | None = None,
        options: HarnessOptions = DEFAULT_OPTIONS,
        search_path: str = "/usr/bin:/bin",
    ) -> ChatGPTTurn:
        assert worktree is None
        start = perf_counter()
        assert closure is not None
        params = ObjectReader(
            prompt.split("Input data (JSON)\n")[1], allow_whitespace=True
        ).object()
        target = params["target"]
        assert isinstance(target, str)
        assert target not in self.started
        self.started.add(target)
        answer = {"checked": None if target == self.bad_target else target}
        with TemporaryDirectory(dir=self.storage_dir) as directory:
            root = Path(directory)
            home, workspace = root / "home", root / "workspace"
            home.mkdir()
            gate = server(
                root,
                home,
                workspace,
                "interrupt" if self.interrupt else "complete",
                prompt=prompt,
                schema=output_schema,
                answer=json.dumps(answer),
                barrier=(str(self.barrier), self.slots)
                if len(self.started) <= self.slots
                else None,
            )
            result = await run_gated_chatgpt_turn(
                gate,
                home=home,
                workspace=AgentWorkspace(workspace, (), (), "/usr/bin:/bin", False),
                scratch=root / "scratch",
                prompt=prompt,
                output_schema=output_schema,
                sink=sink,
                deadline=deadline,
                stop=stop,
                closure=closure,
            )
        assert gate.closed
        assert gate.returncode == 0
        assert closure.evidence is not None
        assert not root.exists()
        if self.interrupt:
            assert result.result.data.subtype == "codex_interrupted"
            self.interrupted.add(target)
        self.seconds += perf_counter() - start
        return result
