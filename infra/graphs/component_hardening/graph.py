from typing import Literal

from pydantic import BaseModel, Field

from kora.graph import (
    PARAMS,
    Copy,
    Input,
    Project,
    Review,
    Rotation,
    RotationTarget,
    Runtime,
    StructuredOutput,
    VcsRef,
    branch,
    graph,
    node,
    select,
)
from kora.harness import Codex
from kora.policy import Retry


class Scope(BaseModel):
    path: str = Field("", max_length=1024)
    focus: str = Field("", max_length=1024)


class Verdict(BaseModel):
    evidence: str = Field(max_length=2048)
    verdict: Literal["confirm", "decline"]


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
    params=Scope,
    review=Review(
        task="component_hardening",
        step="refute",
        field="verdict",
        outcomes=["confirm", "decline"],
        refusals=["decline"],
        baseline="decline",
    ),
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
        prompt="""Audit the selected component. Compare the tree with README.md and
the design index. Find one testable reliability problem, needless complexity,
duplication or dependency on a demo. Stay within scope._rotation.params.path.
Use scope.path and scope.focus only to narrow that component. Read source and
tests. Name the files, the problem and one example that demonstrates it. For a
redundant test or assertion, name the defect it detects and the retained check
that catches it. Set verdict to confirm only for a single proven, safe change.
Otherwise decline and explain why. Do not edit or publish.""",
        output_schema=Verdict,
        retry=Retry(max_attempts=2),
    )
    refute = node.agent(
        "refute",
        harness=Codex(),
        repo="project",
        rev="master",
        inputs=[Input("scope", PARAMS), Input("candidate", audit.summary)],
        prompt="""Independently try to refute the proposed change on the unchanged
tree. No patch or new test is expected yet. Stay within
scope._rotation.params.path. Use scope.path and scope.focus only to narrow
that component. Check the actual source, tests, fixtures, design, public
contracts and dynamic callers. Look for a different input, error or retry that
would change behavior. Record any counterexample in evidence. Before allowing
any test removal, verify that a retained check catches the same defect.
Confirm only a real problem with a safe minimal change. Otherwise decline. Do
not edit or publish.""",
        output_schema=Verdict,
    )
    no_finding = node.transform(
        "no_finding",
        inputs=[Input("audit", audit.summary)],
        op=Project([Copy("reason", "audit.evidence")]),
        output_schema=Note,
    )
    branch(
        "proposed",
        inputs=[Input("audit", audit.summary)],
        when='inputs.audit.verdict == "confirm"',
        then=refute,
        otherwise=no_finding,
    )
    edit = node.agent(
        "edit",
        harness=Codex(),
        repo="project",
        rev="master",
        inputs=[
            Input("scope", PARAMS),
            Input("finding", audit.summary),
            Input("proof", refute.summary),
        ],
        prompt="""Implement just the proven change. Stay within
scope._rotation.params.path. Use scope.path and scope.focus only to narrow
that component. Keep production edits inside scope._rotation.params.path.
Allow only directly related tests in the usual test folder. Read finding and
proof. Preserve public contracts, supported behavior, documented return and
output types, and coverage. Keep or add a durable repository test for each
distinct defect, counterexample and affected behavior. Remove a test or
assertion only if proof identifies the retained coverage. Keep every other
valid assertion intact. Confirm only an actual patch. When uncertain, decline
and leave the tree unchanged. Do not commit or publish.""",
        output_schema=Verdict,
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
        inputs=[Input("proof", refute.summary)],
        when='inputs.proof.verdict == "confirm"',
        then=edit,
        otherwise=unchanged,
    )
    check = node.command(
        "verify", profile="verify_change", workspace=edit.change, timeout_seconds=1200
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
        when='inputs.edit.verdict == "confirm"',
        then=check,
        otherwise=no_change,
    )
    review = node.agent(
        "review",
        harness=Codex(),
        workspace=edit.change,
        inputs=[
            Input("scope", PARAMS),
            Input("tests_passed", select(check.report, "passed")),
            Input("edit", edit.summary),
            Input("finding", audit.summary),
            Input("proof", refute.summary),
        ],
        prompt="""Review the changed tree against finding, proof, edit and
tests_passed. Stay within scope._rotation.params.path. Use scope.path and
scope.focus only to narrow that component. Keep production edits inside
scope._rotation.params.path. Allow only directly related tests in the usual
test folder. Decline an empty patch, failed checks, missing proof, unrelated
edits, lost coverage or unnecessary rewrites of valid assertions. Check that
repository tests cover each defect and distinct counterexample, supported
behavior and documented return and output types. Verify that public and
dynamic uses and fixtures are intact. Confirm only a safe, minimal patch with
passing tests. Do not edit or publish.""",
        output_schema=Verdict,
    )
    publish = node.publish(
        "publish",
        destination="github:reviews",
        mode="live",
        inputs=[
            Input("change", edit.change),
            Input("verification", check.report),
            Input("finding", audit.summary),
            Input("review", review.summary),
        ],
        output_schema=Receipt,
        dedup_key="inputs.change.patch_sha256",
        notify_inbox=True,
    )
    withheld = node.transform(
        "withheld",
        inputs=[Input("review", review.summary)],
        op=Project([Copy("reason", "review.evidence")]),
        output_schema=Note,
    )
    branch(
        "approved",
        inputs=[
            Input("review", review.summary),
            Input("tests_passed", select(check.report, "passed")),
        ],
        when='inputs.review.verdict == "confirm" && inputs.tests_passed',
        then=publish,
        otherwise=withheld,
    )
