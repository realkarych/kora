import inspect
from pathlib import Path

import pytest

import kora
from kora import Client, Graph, KoraClient, compile_graph
from kora.errors import (
    ApiError,
    ClientError,
    CompileIncomplete,
    GraphError,
    KoraError,
    PydanticSchemaError,
    SourceRefusal,
)
from kora.eval import EvaluatorStep
from kora.extensions import EvaluatorStep as ExtensionStep
from kora.extensions import PublisherTarget, StepContract, TriggerAdapter
from kora.graph import CompiledGraph, CompileFindings, Runtime, graph
from kora.harness import GPT_5_4, MEDIUM, Claude, Codex, Pi
from kora.policy import AgentConfig, Retry, RetryOn, ToolPolicy
from kora.protocols import publisher, step, trigger
from tests.engine.graph_output_cases import child
from tests.support.observability import run_python

SOURCE = """from kora import Graph
from kora.graph import PARAMS, Input, JsonType, Runtime, Schema, node
from kora.harness import Codex, GPT_5_4, MEDIUM
from kora.policy import Retry, RetryOn

@Graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    answer = node.agent(
        "answer",
        harness=Codex(model=GPT_5_4, effort=MEDIUM),
        inputs=[Input("data", PARAMS)],
        prompt="Answer.",
        output_schema=Schema(type=JsonType.OBJECT),
        retry=Retry(max_attempts=2, retry_on=[RetryOn.TIMEOUT]),
    )
"""


@pytest.mark.parametrize(
    "first", ["graph", "harness", "policy", "errors", "eval", "extensions"]
)
def test_public_imports_are_independent_of_order_and_server_packages(
    first: str,
) -> None:
    probe = f"""
import sys
import kora
assert not any(name.startswith("kora.") for name in sys.modules)
import kora.{first}
from kora import Client, Graph, KoraClient, compile_graph
import kora.graph, kora.harness, kora.policy, kora.errors, kora.eval, kora.extensions
assert Graph is kora.graph.graph
assert compile_graph is kora.graph.compile_graph
assert Client is KoraClient
forbidden = (
    "kora.engine", "kora.api", "kora.db", "kora.standalone", "kora.plugins",
    "kora.scheduler", "kora.runner", "kora.cel_eval",
    "sqlalchemy", "fastapi", "uvicorn",
)
assert not [name for name in sys.modules if name.startswith(forbidden)]
"""

    result = run_python(["-I", "-c", probe], {})

    assert result.code == 0, result.stderr


def test_public_root_and_extension_contracts() -> None:
    names = {"Graph", "Client", "KoraClient", "compile_graph"}

    exported = set(kora.__all__)

    assert exported == names
    assert Client is KoraClient
    assert inspect.iscoroutinefunction(Client.deploy)
    assert Graph is graph
    assert EvaluatorStep is ExtensionStep
    assert PublisherTarget is publisher.Target
    assert StepContract is step.StepContract
    assert TriggerAdapter is trigger.TriggerAdapter


def test_graph_and_client_errors_share_a_base() -> None:
    runtime = Runtime.LOCAL

    with pytest.raises(GraphError) as caught:
        Graph(namespace="default", runtime=runtime)

    assert isinstance(caught.value, RuntimeError)
    assert issubclass(PydanticSchemaError, SourceRefusal)
    assert issubclass(SourceRefusal, GraphError)
    assert issubclass(CompileIncomplete, GraphError)
    assert all(
        issubclass(cls, KoraError) for cls in (GraphError, ApiError, ClientError)
    )


def test_root_decorator_and_domain_imports_compile(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(SOURCE)

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph), result
    answer = child(result.document, "graph", "nodes", "answer")
    config = child(answer, "config")
    assert config["harness"] == "codex"
    assert config["model"] == GPT_5_4
    assert config["effort"] == MEDIUM
    assert answer["retry"] == {"max_attempts": 2, "retry_on": ["timeout"]}


@pytest.mark.parametrize(
    ("omitted", "owner"),
    [
        ("Codex, ", "kora.harness"),
        (", MEDIUM", "kora.harness"),
        (", RetryOn", "kora.policy"),
    ],
)
def test_compiler_rejects_missing_domain_imports(
    tmp_path: Path, omitted: str, owner: str
) -> None:
    path = tmp_path / "graph.py"
    name = omitted.strip(", ")
    path.write_text(SOURCE.replace(omitted, "", 1))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert (
        result.diagnostics.errors[0].message
        == f"Import {name} from {owner} before using it."
    )


def test_harness_and_policy_types() -> None:
    retry = Retry(max_attempts=2, retry_on=[RetryOn.TIMEOUT])

    options = [runner(model=GPT_5_4, effort=MEDIUM) for runner in (Claude, Codex, Pi)]

    assert all(
        option.model == GPT_5_4 and option.effort == MEDIUM for option in options
    )
    assert retry.retry_on == [RetryOn.TIMEOUT]
    assert "tool_policy" in AgentConfig.model_fields
    assert "allow" in ToolPolicy.model_fields
