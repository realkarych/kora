from pydantic import BaseModel

from kora.graph import (
    PARAMS,
    Copy,
    Input,
    Project,
    Rotation,
    RotationTarget,
    Runtime,
    StructuredOutput,
    VcsRef,
    branch,
    graph,
    node,
)
from kora.harness import Codex
from kora.policy import Retry


class Finding(BaseModel):
    evidence: str
    key: str
    proven: bool


class Decision(BaseModel):
    evidence: str
    approved: bool


class Tests(BaseModel):
    passed: bool


class Note(BaseModel):
    reason: str


class Receipt(BaseModel):
    destination: str
    dry_run: bool
    status: str
    intent_digest: str


@graph(
    namespace="default",
    runtime=Runtime.LOCAL,
    rotation=Rotation(
        targets=[
            RotationTarget(id="api", params={"path": "src/kora/api"}),
            RotationTarget(id="ui", params={"path": "web/src"}),
            RotationTarget(id="cli", params={"path": "src/kora/cli"}),
        ]
    ),
)
def component_hardening() -> None:
    audit = node.agent(
        "audit",
        harness=Codex(),
        repo="project",
        rev="master",
        inputs=[Input("scope", PARAMS)],
        prompt=(
            "Audit only scope._rotation.params.path. Compare its actual behavior "
            "with README.md and the design index. Propose one testable reliability "
            "fix within this component. Include the component ID in the key. Give "
            "file-level proof and a stable short ASCII key for this defect. If "
            "uncertain set proven to false. Do not edit or publish."
        ),
        output_schema=Finding,
        retry=Retry(max_attempts=2),
    )
    refute = node.agent(
        "refute",
        harness=Codex(),
        repo="project",
        rev="master",
        inputs=[Input("candidate", audit.summary)],
        prompt=(
            "Independently try to refute the finding using the source, tests and "
            "design. Look for legitimate callers, supported edge cases and "
            "compatibility obligations. Approve only a proven, safe, minimal "
            "change. Do not edit or publish."
        ),
        output_schema=Decision,
    )
    edit = node.agent(
        "edit",
        harness=Codex(),
        repo="project",
        rev="master",
        inputs=[Input("finding", audit.summary), Input("proof", refute.summary)],
        prompt=(
            "Implement the one proven hardening fix with a regression test. "
            "Preserve public contracts. Leave the tree unchanged if unsure. Set "
            "approved only for an actual patch. Do not commit or publish."
        ),
        output_schema=Decision,
        outputs=[StructuredOutput("summary"), VcsRef("change")],
    )
    unchanged = node.transform(
        "unchanged",
        inputs=[Input("review", refute.summary)],
        op=Project([Copy("reason", "review.evidence")]),
        output_schema=Note,
    )
    branch(
        "proven",
        inputs=[Input("finding", audit.summary), Input("proof", refute.summary)],
        when="inputs.finding.proven && inputs.proof.approved",
        then=edit,
        otherwise=unchanged,
    )
    check = node.command(
        "verify", profile="suite", workspace=edit.change, timeout_seconds=300
    )
    no_change = node.transform(
        "no_change",
        inputs=[Input("edit", edit.summary)],
        op=Project([Copy("reason", "edit.evidence")]),
        output_schema=Note,
    )
    branch(
        "edited",
        inputs=[Input("edit", edit.summary)],
        when="inputs.edit.approved",
        then=check,
        otherwise=no_change,
    )
    review = node.agent(
        "review",
        harness=Codex(),
        workspace=edit.change,
        inputs=[
            Input("tests", check.report),
            Input("edit", edit.summary),
            Input("finding", audit.summary),
        ],
        prompt=(
            "Review the changed tree against the finding. Reject an empty patch, "
            "failed verification, lost coverage, regressions or unrelated changes. "
            "Do not edit or publish."
        ),
        output_schema=Decision,
    )
    publish = node.publish(
        "publish",
        destination="github:reviews",
        mode="live",
        inputs=[
            Input("change", edit.change),
            Input("verification", check.result),
            Input("finding", audit.summary),
            Input("review", review.summary),
        ],
        output_schema=Receipt,
        dedup_key="inputs.finding.key",
        notify_inbox=True,
    )
    withheld = node.transform(
        "withheld",
        inputs=[Input("review", review.summary)],
        op=Project([Copy("reason", "review.evidence")]),
        output_schema=Note,
    )
    verified = node.transform(
        "verified",
        inputs=[Input("report", check.report)],
        op=Project([Copy("passed", "report.passed")]),
        output_schema=Tests,
    )
    branch(
        "approved",
        inputs=[
            Input("edit", edit.summary),
            Input("review", review.summary),
            Input("check", verified.output),
        ],
        when="inputs.edit.approved && inputs.review.approved && inputs.check.passed",
        then=publish,
        otherwise=withheld,
    )
