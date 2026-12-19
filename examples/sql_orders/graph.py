from kora.artifacts import StructuredOutput, VcsRef
from pydantic import BaseModel, Field

from kora import approval, graph, node


class SqlOrdersParams(BaseModel):
    day: str = Field(min_length=10, max_length=10)
    min_savings_pct: int = Field(default=20, ge=1, le=99)


class PatchSummary(BaseModel):
    strategy: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


@graph(
    namespace="example",
    repo="sql-orders",
    rev="main",
    runtime="local",
    vcs="git",
    params=SqlOrdersParams,
)
def sql_orders() -> None:
    join_patch = node.agent(
        "cand_join",
        harness="claude",
        prompt=(
            "Replace the materialized CTE with an INNER JOIN on customers. "
            "Leave the patch in orders.sql for Kora to publish."
        ),
        inputs={"data": "$params"},
        output={"change": VcsRef, "summary": StructuredOutput},
        output_schema=PatchSummary,
        trust_repo_config=False,
    )
    filter_patch = node.agent(
        "cand_filter",
        harness="claude",
        prompt=(
            "Filter orders by day before joining customers with a LEFT JOIN. "
            "Leave the patch in orders.sql for Kora to publish."
        ),
        inputs={"data": "$params"},
        output={"change": VcsRef, "summary": StructuredOutput},
        output_schema=PatchSummary,
        trust_repo_config=False,
    )
    bench_join = node.command(
        "bench_join",
        cmd=["python", "-I", "examples/sql_orders/compare.py", "--json"],
        workspace=join_patch.change,
        output={"report": StructuredOutput},
        output_file="report.json",
    )(change=join_patch.change)
    bench_filter = node.command(
        "bench_filter",
        cmd=["python", "-I", "examples/sql_orders/compare.py", "--json"],
        workspace=filter_patch.change,
        output={"report": StructuredOutput},
        output_file="report.json",
    )(change=filter_patch.change)
    winner = node.command(
        "select_winner",
        cmd=["python", "-I", "examples/sql_orders/compare.py", "--select"],
        output={"winner": StructuredOutput},
        output_file="winner.json",
    )(
        left_change=join_patch.change,
        right_change=filter_patch.change,
        left_report=bench_join.report,
        right_report=bench_filter.report,
        left_gate=bench_join,
        right_gate=bench_filter,
    )
    approval(
        "approve",
        channel="vcs",
        timeout="1h",
        on_expiry="fail",
        draft=True,
        binds={
            "vcs_ref": "inputs.winner.change",
            "gate_digests": [
                "inputs.gate",
                "inputs.left_gate",
                "inputs.right_gate",
            ],
        },
    )(
        winner=winner.winner,
        gate=winner,
        left_change=join_patch.change,
        right_change=filter_patch.change,
        left_gate=bench_join,
        right_gate=bench_filter,
    )
