from dataclasses import dataclass

from kora.db.graph_value_json import TextBudget
from kora.db.usage_context import UsageBinding
from kora.engine.graph_execution_contract import CheckedExecutionContract
from kora.engine.graph_types import read_document
from kora.engine.usage_acceptance import UsageMapping, UsageRefusal, UsageRejected
from kora.ir.agent_chain import literal_agent_config
from kora.ir.config import AgentConfig, CommandConfig
from kora.ir.cost import Basis, BillingClass
from kora.ir.personal_dag import personal_node, supported_dag
from kora.ir.topology import AgentNode


@dataclass(frozen=True, repr=False)
class UsageContext(UsageBinding):
    mapping: UsageMapping


def prepare_usage_context(
    checked: CheckedExecutionContract,
    run_id: str,
    node_path: str,
    *,
    max_ir_bytes: int,
    personal_pi: bool = False,
) -> UsageContext:
    document = read_document(checked.canonical_ir, TextBudget(max_ir_bytes))
    selected = document.graph.nodes.get(node_path)
    if selected is None and "@" in node_path and supported_dag(document.graph):
        selected = personal_node(document.graph, node_path)
    allowed: frozenset[tuple[Basis, BillingClass]] = frozenset()
    corrections: frozenset[tuple[Basis, Basis]] = frozenset()
    if selected is None:
        raise UsageRejected(UsageRefusal.MAPPING)
    config = selected.config
    if isinstance(config, AgentConfig):
        family = config.harness.partition(":")[0]
        if family == "claude":
            allowed = frozenset(
                (basis, billing)
                for basis in ("price_table", "harness_list")
                for billing in ("api_key", "subscription", "managed")
            )
            corrections = frozenset({("price_table", "harness_list")})
        elif family == "codex":
            allowed = frozenset(
                {("price_table", "subscription"), ("price_table", "api_key")}
            )
        elif (
            personal_pi
            and family == "pi"
            and isinstance(selected, AgentNode)
            and literal_agent_config(selected, named=True)
        ):
            allowed = frozenset({("price_table", "subscription")})
        elif family in {"fake", "pi"}:
            allowed = frozenset({("price_table", "api_key")})
        else:
            raise UsageRejected(UsageRefusal.MAPPING)
    elif not isinstance(config, CommandConfig):
        raise UsageRejected(UsageRefusal.MAPPING)
    return UsageContext(
        checked.scope.namespace_id,
        run_id,
        checked.scope.graph_id,
        checked.scope.version_id,
        checked.pin.execution_contract_digest,
        node_path,
        UsageMapping(allowed, corrections, False),
    )
