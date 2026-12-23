from collections.abc import Callable
from typing import TypeVar

from pydantic import MISSING

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    ObjectReader,
    TextBudget,
    quoted,
    render_object,
)
from kora.engine.graph_types import read_document
from kora.ir.config import Retry
from kora.ir.json import JsonObject
from kora.ir.personal_dag import supported_dag
from kora.ir.topology import GraphBody, Node, Subgraph, SubgraphNode

INTERPRETATION = "kora.disabled-retry-policies.v1"
PERSONAL_RETRIES = "kora.personal-retry-policies.v1"
SUBGRAPH_RETRIES = "kora.subgraph-retry-policies.v2"
INTERPRETATION_KEY = '{"interpretation":'
SECTION_PREFIX = INTERPRETATION_KEY + '"' + INTERPRETATION + '","nodes":'
NODE_PREFIX = '{"retry":'
NODE_RUNTIME = ',"provider_retry":{"max_wait":"0s"},"infrastructure_retry":'
T = TypeVar("T")


def ordinary_policy_text(
    retry: Retry | MISSING,
    budget: TextBudget,
    *,
    body: bool = False,
    personal: bool = False,
) -> str:
    policy: JsonObject = {"max_attempts": 1}
    if retry is not MISSING:
        if retry.max_attempts is not MISSING and retry.max_attempts != 1:
            if not personal and (
                not body
                or retry.strategy not in (MISSING, "fresh")
                or retry.retry_on is MISSING
                or any(item.value != "attempt_failed" for item in retry.retry_on)
                or any(
                    field is not MISSING
                    for field in (
                        retry.initial_interval,
                        retry.max_interval,
                        retry.backoff_coefficient,
                        retry.predicate,
                    )
                )
            ):
                raise GraphValueRejected(GraphValueFailure.VERSION)
            policy["max_attempts"] = retry.max_attempts
        if retry.initial_interval is not MISSING:
            policy["initial_interval"] = retry.initial_interval
        if retry.backoff_coefficient is not MISSING:
            policy["backoff_coefficient"] = retry.backoff_coefficient
        if retry.max_interval is not MISSING:
            policy["max_interval"] = retry.max_interval
        if retry.retry_on is not MISSING:
            policy["retry_on"] = [error.value for error in retry.retry_on]
        if retry.non_retryable is not MISSING:
            policy["non_retryable"] = [error.value for error in retry.non_retryable]
        if retry.predicate is not MISSING:
            policy["predicate"] = retry.predicate
        if retry.strategy is not MISSING:
            policy["strategy"] = retry.strategy
    return render_object(policy, budget)


def named_policy_map(
    records: dict[str, T], render: Callable[[T], str], budget: TextBudget
) -> str:
    budget.reserve(2)
    keys = [(quoted(name, budget), record) for name, record in records.items()]
    keys.sort(key=lambda entry: entry[0])
    entries: list[str] = []
    for name, record in keys:
        budget.reserve(len(name) + 1 + int(bool(entries)))
        entries.append(name + ":" + render(record))
    return "{" + ",".join(entries) + "}"


def node_policy_text(
    node: Node, infrastructure: str, budget: TextBudget, personal: bool
) -> str:
    budget.reserve(len(NODE_PREFIX) + len(NODE_RUNTIME) + len(infrastructure) + 1)
    ordinary = ordinary_policy_text(node.retry, budget, personal=personal)
    return NODE_PREFIX + ordinary + NODE_RUNTIME + infrastructure + "}"


def node_policy_map(
    body: GraphBody, infrastructure: str, budget: TextBudget, personal: bool
) -> str:
    return named_policy_map(
        body.nodes,
        lambda node: node_policy_text(node, infrastructure, budget, personal),
        budget,
    )


def body_policy_text(
    body: Subgraph,
    infrastructure: str,
    budget: TextBudget,
    enabled: bool,
    personal: bool,
) -> str:
    budget.reserve(len('{"retry":,"nodes":}'))
    retry = ordinary_policy_text(body.retry, budget, body=enabled)
    nodes = node_policy_map(body, infrastructure, budget, personal)
    return '{"retry":' + retry + ',"nodes":' + nodes + "}"


def derive_retry_policies(
    ir_text: str, budget: TextBudget, subgraph_retries: bool = False
) -> str:
    document = read_document(ir_text, budget)
    provider = document.runtime.provider_retry
    if (
        provider is not MISSING
        and provider.max_wait is not MISSING
        and any(character in "123456789" for character in provider.max_wait)
    ):
        raise GraphValueRejected(GraphValueFailure.VERSION)
    graph = document.graph
    definitions = {} if graph.subgraphs is MISSING else graph.subgraphs
    enabled = {
        name
        for name, body in definitions.items()
        if body.retry is not MISSING
        and body.retry.max_attempts is not MISSING
        and body.retry.max_attempts > 1
    }
    node_retries = any(
        node.retry is not MISSING
        and node.retry.max_attempts is not MISSING
        and node.retry.max_attempts > 1
        for scope in (graph, *definitions.values())
        for node in scope.nodes.values()
    )
    personal = (node_retries or bool(enabled)) and supported_dag(graph)
    if subgraph_retries or (enabled and personal):
        referenced = {
            node.config.body
            for node in graph.nodes.values()
            if isinstance(node, SubgraphNode)
        }
        if not enabled or not enabled.issubset(referenced):
            raise GraphValueRejected(GraphValueFailure.VERSION)
        subgraph_retries = True
    interpretation = INTERPRETATION
    if personal and node_retries:
        interpretation = PERSONAL_RETRIES
    elif subgraph_retries:
        interpretation = SUBGRAPH_RETRIES
    prefix = SECTION_PREFIX.replace(INTERPRETATION, interpretation)
    budget.reserve(len(prefix) + len(',"subgraphs":}'))
    infrastructure = ordinary_policy_text(document.runtime.infrastructure_retry, budget)
    nodes = node_policy_map(document.graph, infrastructure, budget, personal)
    subgraphs = named_policy_map(
        definitions,
        lambda body: body_policy_text(
            body, infrastructure, budget, subgraph_retries, personal
        ),
        budget,
    )
    return prefix + nodes + ',"subgraphs":' + subgraphs + "}"


def build_graph_retry_policies(
    ir_text: str, *, max_encoded_bytes: int, subgraph_retries: bool = False
) -> str:
    return derive_retry_policies(
        ir_text, TextBudget(max_encoded_bytes), subgraph_retries
    )


def read_graph_retry_policies(
    ir_text: str, value: object, *, max_encoded_bytes: int
) -> str:
    budget = TextBudget(max_encoded_bytes)
    saved = render_object(value, budget, reject_aliases=True)
    reader = ObjectReader(saved)
    reader.take(INTERPRETATION_KEY)
    version = reader.string()
    if version not in (INTERPRETATION, SUBGRAPH_RETRIES, PERSONAL_RETRIES):
        raise GraphValueRejected(GraphValueFailure.VERSION)
    if saved != derive_retry_policies(ir_text, budget, version == SUBGRAPH_RETRIES):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return saved
