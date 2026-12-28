from kora.graph import (
    ApprovalChannel,
    Harness,
    Input,
    OnExpiry,
    Runtime,
    StructuredOutput,
    Vcs,
    approval,
    graph,
    node,
)


@graph(namespace="example", repo="", rev="main", runtime=Runtime.LOCAL, vcs=Vcs.GIT)
def skeleton() -> None:
    prepare = node.agent(
        "agent",
        harness=Harness.CLAUDE,
        prompt="Summarize the repository.",
        outputs=[StructuredOutput("summary")],
    )
    check = node.command("gate", cmd=["printf", "checked"])
    check.after(prepare)
    approval(
        "approve",
        channel=ApprovalChannel.CLI,
        timeout="1h",
        on_expiry=OnExpiry.FAIL,
        inputs=[Input("gate", check)],
    )
