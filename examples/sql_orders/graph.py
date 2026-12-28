from pydantic import BaseModel, Field

from kora.graph import (
    PARAMS,
    ApprovalBindings,
    ApprovalChannel,
    ApprovalTarget,
    Harness,
    Input,
    OnExpiry,
    Runtime,
    StructuredOutput,
    Vcs,
    VcsRef,
    approval,
    graph,
    node,
)


class Params(BaseModel):
    day: str = Field(min_length=10, max_length=10)
    min_savings_pct: int = Field(default=20, ge=1, le=99)


class PatchSummary(BaseModel):
    strategy: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


@graph(
    namespace="example",
    repo="sql-orders",
    rev="main",
    runtime=Runtime.LOCAL,
    vcs=Vcs.GIT,
    params=Params,
)
def sql_orders() -> None:
    join_patch = node.agent(
        "cand_join",
        harness=Harness.CLAUDE,
        prompt=(
            "Replace the materialized CTE with an INNER JOIN on customers. "
            "Leave the patch in orders.sql for Kora to publish."
        ),
        inputs=[Input("data", PARAMS)],
        outputs=[VcsRef("change"), StructuredOutput("summary")],
        output_schema=PatchSummary,
        trust_repo_config=False,
    )
    filter_patch = node.agent(
        "cand_filter",
        harness=Harness.CLAUDE,
        prompt=(
            "Filter orders by day before joining customers with a LEFT JOIN. "
            "Leave the patch in orders.sql for Kora to publish."
        ),
        inputs=[Input("data", PARAMS)],
        outputs=[VcsRef("change"), StructuredOutput("summary")],
        output_schema=PatchSummary,
        trust_repo_config=False,
    )
    bench_join = node.command(
        "bench_join",
        cmd=["python", "-I", "examples/sql_orders/compare.py", "--json"],
        workspace=join_patch.change,
        outputs=[StructuredOutput("report")],
        output_file="report.json",
        inputs=[Input("change", join_patch.change)],
    )
    bench_filter = node.command(
        "bench_filter",
        cmd=["python", "-I", "examples/sql_orders/compare.py", "--json"],
        workspace=filter_patch.change,
        outputs=[StructuredOutput("report")],
        output_file="report.json",
        inputs=[Input("change", filter_patch.change)],
    )
    winner = node.command(
        "select_winner",
        cmd=["python", "-I", "examples/sql_orders/compare.py", "--select"],
        outputs=[StructuredOutput("winner")],
        output_file="winner.json",
        inputs=[
            Input("left_change", join_patch.change),
            Input("right_change", filter_patch.change),
            Input("left_report", bench_join.report),
            Input("right_report", bench_filter.report),
            Input("left_gate", bench_join),
            Input("right_gate", bench_filter),
        ],
    )
    approval(
        "approve",
        channel=ApprovalChannel.VCS,
        timeout="1h",
        on_expiry=OnExpiry.FAIL,
        draft=True,
        binds=ApprovalBindings(
            vcs_ref=ApprovalTarget.WINNER_CHANGE,
            gate_digests=[
                "inputs.gate",
                "inputs.left_gate",
                "inputs.right_gate",
            ],
        ),
        inputs=[
            Input("winner", winner.winner),
            Input("gate", winner),
            Input("left_change", join_patch.change),
            Input("right_change", filter_patch.change),
            Input("left_gate", bench_join),
            Input("right_gate", bench_filter),
        ],
    )
