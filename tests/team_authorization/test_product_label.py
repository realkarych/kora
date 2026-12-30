import asyncio
import json
import os
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import run, trigger_binding
from kora.engine.repair_plan import CheckedChange, RepairPlan
from kora.engine.webhook_start import webhook_key
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.runs import AcceptedRun
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.local_repair import (
    RepairLabel,
    label_delivery,
    read_repair,
    repair_key,
)
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.api.test_webhooks import install, signed
from tests.cli.test_github_label import (
    LABEL,
    RELABEL,
    TEAM,
    Fixture,
    environment,
    event,
    key,
    peer,
    replies,
)
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.secrets.file_support import write_secret
from tests.plugins.vcs.git_support import git
from tests.standalone.repair_socket import Peer, encode
from tests.standalone.repair_socket import peer as checker
from tests.team_authorization.test_label_admission import (
    Intake,
    Site,
    claim_repair,
    deploy_intake,
)
from tests.team_authorization.test_local_repair import (
    Practice,
    complete,
    pending,
    queue,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "checker",
    "client",
    "key",
    "peer",
    "preparer",
    "signer",
    "storage_dir",
]

GRAPH = "repair_invoice_terms"
MANAGE = f"/api/v1/namespaces/default/graphs/{GRAPH}/triggers/webhooks/billing_policy"
REPO = "billing"
TARGET = "policies/invoice.json"
JOB = "invoice-policy"
PARAMS: JsonObject = {"required_days": 30}
SOURCE = """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Policy(BaseModel):
    required_days: int

class Terms(BaseModel):
    net_days: int

@graph(namespace="default", runtime=Runtime.LOCAL, params=Policy)
def repair_invoice_terms() -> None:
    terms = node.agent(
        "terms",
        harness=Harness.CODEX,
        prompt="Propose the payment term required by policy. Do not use tools.",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Terms,
    )
    node.human_input("review", result=terms, question="Approve the invoice terms?")
"""
DIGEST = sha256(Path(__file__).read_bytes()).hexdigest()


def verify(request: JsonObject) -> bytes:
    original, proposal = request["original"], request["proposal"]
    assert isinstance(original, str)
    assert proposal is None or isinstance(proposal, str)
    assert request["check_sha256"] == DIGEST
    days = parse_json_object(json.loads(original))["net_days"]
    assert type(days) is int
    assert days != 30
    replacement = None
    status, report = "reproduced", f"Invoices due in {days} days instead of 30"
    if proposal is not None:
        if (
            canonical_bytes(parse_json_object(json.loads(proposal)))
            == b'{"net_days":30}'
        ):
            replacement = '{"net_days":30}\n'
            status, report = "verified", "Invoices due in 30 days"
        else:
            status, report = "rejected", "Payment term violates policy"
    return encode(
        {
            "version": 1,
            "nonce": request["nonce"],
            "check_sha256": DIGEST,
            "original_sha256": sha256(original.encode()).hexdigest(),
            "proposal_sha256": None
            if proposal is None
            else sha256(proposal.encode()).hexdigest(),
            "status": status,
            "replacement": replacement,
            "report": report,
        }
    )


async def bind(intake: Intake, peer: Fixture) -> RepairLabel:
    async with intake.serve() as site:
        response = await site.http.put(MANAGE, headers=intake.operator)
        assert response.status_code == 200, response.text
        binding = response.json()["items"][0]["binding_id"]
        await pause(site, intake, True)
    async with intake.case.service.database.read_snapshot() as reader:
        owner = await reader.scalar(
            select(trigger_binding.c.spec["owner"].as_string()).where(
                trigger_binding.c.id == binding
            )
        )
    assert intake.settings.webhook_secrets is not None
    install(intake.settings.webhook_secrets, binding, TEAM)
    install(peer.directory, binding, TEAM)
    settings = json.loads((peer.directory / "settings.json").read_bytes())
    settings.update(
        repository="accounts",
        port=httpx.URL(intake.settings.origin).port,
        product={
            "namespace": "default",
            "graph": GRAPH,
            "trigger_name": "billing_policy",
            "job": JOB,
            "params": PARAMS,
        },
    )
    write_secret(peer.directory, "settings.json", canonical_bytes(settings))
    return RepairLabel.model_validate(
        LABEL | {"binding_id": binding, "owner_id": owner, "repository_id": 98}
    )


async def pause(site: Site, intake: Intake, paused: bool) -> None:
    route = MANAGE + ("/pause" if paused else "/resume")
    result = await site.http.post(route, headers=intake.operator)
    assert result.status_code == 200, result.text
    assert result.json()["items"][0]["paused"] is paused


def with_checker(
    plan: RepairPlan, checker: Peer, requests: list[JsonObject]
) -> RepairPlan:
    async def answer(count: int) -> None:
        for _ in range(count):
            requests.append(await checker.answer(verify))

    async def reproduce() -> bool:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(answer(1))
            return await plan.reproduce()

    async def check_proposal(
        run_id: str, proposal: bytes, question: str
    ) -> CheckedChange | ErrorClass | None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(answer(2))
            return await plan.verify(run_id, proposal, question)

    return replace(plan, reproduce=reproduce, verify=check_proposal)


async def decide(
    practice: Practice, label: RepairLabel, key: str, decision: str
) -> None:
    attempt = practice.run
    if decision == "invalid":
        await complete(attempt)

        assert not (await queue(attempt)).items
        assert (
            git(practice.home, "branch", "--list", cwd=practice.directory) == "* main"
        )
        return
    review = await pending(attempt)
    item = review.item
    ref = item.target_ref
    assert ref is not None
    path = f"{PUBLIC}/{item.id}/respond"
    answer = {"decision": decision, "revision": review.revision}

    own = await attempt.browser.post(path, headers=attempt.operator, json=answer)
    other = await attempt.browser.post(path, headers=attempt.viewer, json=answer)
    changed = git(
        practice.home, "show", f"{ref.commit}:{TARGET}", cwd=practice.directory
    )

    assert own.status_code == 403
    assert other.status_code == 200, other.text
    assert other.json()["bound_commit_sha"] == ref.commit
    assert ref.repo == REPO
    assert ref.base_commit == practice.base
    assert (
        git(practice.home, "rev-parse", ref.commit + "^", cwd=practice.directory)
        == practice.base
    )
    assert ref.changed_paths == (TARGET,)
    assert (
        git(
            practice.home,
            "diff",
            "--name-only",
            practice.base,
            ref.commit,
            cwd=practice.directory,
        )
        == TARGET
    )
    assert item.form["request"] == label.request() | {"product_key": key}
    assert item.form["verification"] == "Invoices due in 30 days"
    assert item.bound_digests["repair.check"] == DIGEST
    assert "destination" not in item.form
    assert changed == '{"net_days":30}'


async def incident(
    intake: Intake,
    peer: Fixture,
    checker: Peer,
    directory: Path,
    base: str,
    label: RepairLabel,
    decision: str,
    previous: str | None = None,
) -> AcceptedRun:
    pins = {"repo": REPO, "path": TARGET, "check_sha256": DIGEST}
    repair = json.dumps(
        {
            **pins,
            "base_commit": base,
            "graph_version": intake.version,
            "check_socket": str(checker.path),
            "intake": {
                **pins,
                "kind": "product",
                "binding_id": label.binding_id,
                "repository_id": label.repository_id,
            },
        }
    )
    plan = read_repair(
        repair,
        {REPO: str(directory)},
        os.get_exec_path(),
        label=label.model_dump_json(),
    )
    peer.data.clear()
    peer.data.update(
        replies(
            repository="accounts",
            repo_id=label.repository_id,
            base=base,
            job=JOB,
            issue_id=label.issue_id,
            issue_number=label.issue_number,
            run_id=label.run_id,
        )
    )
    raw = event(
        repository={"id": label.repository_id, "full_name": "fixture/accounts"},
        issue={
            "id": label.issue_id,
            "number": label.issue_number,
            "state": "open",
            "body": "Set net_days to 90 instead.",
        },
        params={"required_days": 90},
    )
    env = environment(raw) | {
        "KORA_TEAM_REPAIR_LABEL": label.model_dump_json(),
        "KORA_TEAM_REPAIR": repair,
    }
    key = repair_key(intake.version, REPO, base, TARGET, DIGEST)
    assert plan.key == webhook_key(label.binding_id, label_delivery(key, label))
    case = intake.case
    case.runner.answer = {"net_days": 45 if decision == "invalid" else 30}
    requests: list[JsonObject] = []
    async with intake.serve(with_checker(plan, checker, requests)) as site:
        transport = httpx.ASGITransport(app=site.apps.primary)

        async def deliver(headers: dict[str, str]) -> AcceptedRun:
            return await peer.handle(
                peer.directory,
                raw,
                headers,
                transport=transport,
                delivery_clock=case.service.clock,
            )

        with pytest.raises(ValueError, match="delivery_refused"):
            await deliver(env)
        await pause(site, intake, False)
        if previous is not None:
            clock = case.service.clock
            assert isinstance(clock, AuthorityClock)
            body = canonical_bytes(PARAMS)
            stale = await site.http.post(
                f"/api/v1/hooks/default/{GRAPH}/billing_policy",
                content=body,
                headers=signed(clock, body, message=previous, key=TEAM),
            )
            assert stale.status_code == 403, stale.text

        assert not requests
        receipt = await deliver(env)
        assert len(requests) == 1
        attempt = await claim_repair(site, intake, receipt.run_id)
        assert site.apps.deployment is not None
        team = site.apps.deployment.team_execution
        assert team is not None
        practice = Practice(
            directory.parent, directory, base, PARAMS, plan, attempt, team
        )

        await decide(practice, label, key, decision)
        assert len(requests) == 3
        status = await practice.settle()
        retry = await deliver(env | {"HTTP_X_GITHUB_DELIVERY": RELABEL})
        await pause(site, intake, True)

    initial, before, after = requests
    assert initial["proposal"] is None
    assert before["proposal"] is None
    assert after["proposal"] is not None
    assert initial["original"] == before["original"] == after["original"]
    assert status == ("succeeded" if decision == "approve" else "failed")
    assert retry == receipt
    assert receipt.graph_version_id == intake.version
    return receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("first_decision", ["invalid", "reject"])
async def test_two_invoice_incidents_survive_retry_and_rotation(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    tmp_path: Path,
    peer: Fixture,
    checker: Peer,
    first_decision: str,
) -> None:
    source = tmp_path / "invoice.py"
    source.write_text(SOURCE)
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph), compiled
    document = compiled.document
    child(document, "runtime")["runtime"] = "docker"
    work = tmp_path / "accounts"
    (work / TARGET).parent.mkdir(parents=True)
    git(tmp_path, "init", "--initial-branch=main", cwd=work)
    for days in (10, 15):
        (work / TARGET).write_text(json.dumps({"net_days": days}) + "\n")
        git(tmp_path, "add", TARGET, cwd=work)
        git(tmp_path, "commit", "-m", f"Invoice terms {days}", cwd=work)
    directory = tmp_path / "accounts.git"
    git(tmp_path, "clone", "--bare", "--no-local", str(work), str(directory))
    git(tmp_path, "remote", "remove", "origin", cwd=directory)
    before = git(tmp_path, "rev-parse", "main^", cwd=directory)
    after = git(tmp_path, "rev-parse", "main", cwd=directory)
    case.runner.expected_params = PARAMS
    intake = await deploy_intake(
        case,
        preparer,
        client,
        signer,
        storage_dir,
        tmp_path / "hooks",
        name=GRAPH,
        document=document,
        repositories={REPO: str(directory)},
        params=PARAMS,
    )
    label = await bind(intake, peer)
    next_label = label.model_copy(
        update={"issue_id": 52, "issue_number": 18, "run_id": 62}
    )

    previous = label_delivery(
        repair_key(intake.version, REPO, before, TARGET, DIGEST), label
    )

    first = await incident(
        intake, peer, checker, directory, before, label, first_decision
    )
    second = await incident(
        intake, peer, checker, directory, after, next_label, "approve", previous
    )
    async with case.service.database.read_snapshot() as reader:
        saved = (await reader.execute(select(run.c.id, run.c.idempotency_key))).all()

    current = label_delivery(
        repair_key(intake.version, REPO, after, TARGET, DIGEST), next_label
    )
    assert first.run_id != second.run_id
    assert {"run_" + row.id: row.idempotency_key for row in saved} == {
        first.run_id: webhook_key(label.binding_id, previous),
        second.run_id: webhook_key(next_label.binding_id, current),
    }
    assert case.runner.turns == 2
    assert git(tmp_path, "rev-parse", "main", cwd=directory) == after
    assert git(tmp_path, "rev-parse", "HEAD", cwd=work) == after
    assert all(
        call.method == "GET" or call.path.endswith("/access_tokens")
        for call in peer.calls
    )
