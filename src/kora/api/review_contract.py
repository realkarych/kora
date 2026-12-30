from dataclasses import replace
from enum import StrEnum

from pydantic import MISSING, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_limits import IDENTITY
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.run_reviews import ReviewSource, source_record
from kora.engine.checkout_eval import CHECKOUT_FILE
from kora.engine.graph_version_identity import (
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.ir.document import GraphDocument
from kora.ir.export import export_ir
from kora.ir.first_slice_configuration import review_field
from kora.ir.json import JsonValue
from kora.ir.personal_dag import personal_extension
from kora.ir.personal_extensions import Evaluator
from kora.ir.review import ReviewRule
from kora.ir.topology import AgentNode, CommandNode, Graph


class Legacy(StrEnum):
    CI = "ci_decision"
    CHECKOUT = "flaky_test"

    @property
    def outcomes(self) -> tuple[str, ...]:
        if self is Legacy.CI:
            return ("inspect_test", "inspect_runner", "get_upstream_log")
        return ("change",)


Contract = Legacy | ReviewRule


def review_task(rule: Contract | None, graph: str) -> str:
    return rule.task if isinstance(rule, ReviewRule) else rule or graph


def _legacy(name: str) -> Legacy | None:
    return next((task for task in Legacy if task == name), None)


def _accepts_label(field: JsonValue, choices: tuple[str, ...]) -> bool:
    if not isinstance(field, dict):
        return False
    labels = field.get("enum")
    return any(
        ("const" not in field or field["const"] == choice)
        and ("enum" not in field or isinstance(labels, list) and choice in labels)
        for choice in choices
    )


def _example_rule(node: AgentNode) -> Legacy | None:
    schema = node.config.output_schema
    if schema is MISSING:
        return None
    props = schema.get("properties")
    if not isinstance(props, dict):
        return None
    if (
        set(props) == {"next_action", "quote"}
        and review_field(node, "next_action")
        and review_field(node, "quote")
        and _accepts_label(props["next_action"], Legacy.CI.outcomes)
    ):
        return Legacy.CI
    seconds = props.get("seconds")
    required = schema.get("required")
    if (
        set(props) == {"file", "action", "seconds"}
        and review_field(node, "file")
        and review_field(node, "action")
        and isinstance(required, list)
        and "seconds" in required
        and isinstance(seconds, dict)
        and seconds.get("type") == "integer"
        and _accepts_label(props["file"], (CHECKOUT_FILE,))
        and _accepts_label(props["action"], ("sleep", "wait_for_update"))
    ):
        return Legacy.CHECKOUT
    return None


def _implicit(graph: Graph) -> Contract | None:
    evaluators = [
        name
        for name, node in graph.nodes.items()
        if isinstance(node, CommandNode)
        and isinstance(personal_extension(export_ir(node.config)), Evaluator)
    ]
    if len(evaluators) == 1:
        try:
            return ReviewRule(
                kind="field_equals.v1",
                task="evaluator",
                step=evaluators[0],
                field="outcome",
                outcomes=("pass", "fail", "incomplete"),
                refusals=("fail", "incomplete"),
                baseline="fail",
            )
        except ValidationError:
            return None
    if len(graph.nodes) == 1:
        node = next(iter(graph.nodes.values()))
        if isinstance(node, AgentNode):
            return _example_rule(node)
    return None


def graph_contract(graph: Graph) -> Contract | None:
    return graph.review if graph.review is not MISSING else _implicit(graph)


async def read_contract(
    reader: AsyncConnection, ns: str, item: ReviewSource
) -> tuple[Contract | None, Graph | None]:
    if item.legacy_encoding:
        return _legacy(item.graph.name), None
    pin = GraphVersionPin(
        item.graph.graph_id, item.graph.version_id, item.contract_digest
    )
    version = await acquire_graph_version(
        reader,
        ns,
        pin.graph_id,
        pin.version_id,
        max_encoded_bytes=IDENTITY.max_encoded_bytes,
    )
    if version is None:
        raise ValueError("missing graph version")
    checked = read_graph_version_identity(version, pin, limits=IDENTITY)
    graph = GraphDocument.model_validate(checked.values.ir).graph
    return graph_contract(graph), graph


async def contract(
    reader: AsyncConnection, ns: str, item: ReviewSource
) -> Contract | None:
    rule, _ = await read_contract(reader, ns, item)
    return rule


async def review_source(
    reader: AsyncConnection, ns: str, identity: str
) -> ReviewSource:
    item = await source_record(reader, ns, identity)
    if item.origin != "production" or item.graph.name not in (
        "review_checkout_learning",
        "improve_ci_decision",
    ):
        return item
    rule, graph = await read_contract(reader, ns, item)
    if graph is None or graph.id != item.graph.name or rule is None:
        return replace(item, origin="unknown")
    return item
