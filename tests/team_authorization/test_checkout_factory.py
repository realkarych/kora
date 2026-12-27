import json
import os
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from kora.db.tables import run
from kora.ir.vcs_ref_json import canonical_bytes
from kora.standalone.local_repair import RepairLabel, read_repair
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.api.test_webhooks import install
from tests.cli.test_flaky_publisher_app import LIVE, AppHost, running_app
from tests.cli.test_flaky_verifier import verifier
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
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.secrets.file_support import write_secret
from tests.support.github_host import NUMBER
from tests.team_authorization.test_label_admission import (
    Delivery,
    claim_repair,
    delivery,
)
from tests.team_authorization.test_local_repair import BASE, Practice, pending
from tests.team_authorization.test_repair_publication import (
    Stand,
    bind_review,
    checkout_simulation,
)
from tests.team_authorization.test_team_worker import case

__all__ = [
    "api_capture",
    "case",
    "client",
    "delivery",
    "key",
    "peer",
    "preparer",
    "signer",
    "storage_dir",
    "verifier",
]


async def configure_intake(delivery: Delivery, peer: Fixture) -> RepairLabel:
    intake = delivery.intake
    async with intake.serve() as site:
        binding = await site.http.put(
            BASE + "/triggers/webhooks/checkout_issue", headers=intake.operator
        )
    assert binding.status_code == 200, binding.text
    binding_id = binding.json()["items"][0]["binding_id"]
    assert intake.settings.webhook_secrets is not None
    install(intake.settings.webhook_secrets, binding_id, TEAM)
    install(peer.directory, binding_id, TEAM)
    settings = peer.directory / "settings.json"
    config = json.loads(settings.read_bytes())
    config.update(
        owner=LIVE.owner,
        repository=LIVE.repository,
        port=httpx.URL(intake.settings.origin).port,
    )
    write_secret(peer.directory, settings.name, canonical_bytes(config))
    peer.data.clear()
    peer.data.update(
        replies(
            owner=LIVE.owner,
            repository=LIVE.repository,
            repo_id=LIVE.repository_id,
            base=delivery.plan.base,
        )
    )
    return RepairLabel.model_validate(
        LABEL
        | {
            "binding_id": binding_id,
            "owner_id": delivery.label.owner_id,
            "repository_id": LIVE.repository_id,
        }
    )


@pytest_asyncio.fixture
async def submitted(
    delivery: Delivery, peer: Fixture, tmp_path: Path
) -> AsyncGenerator[Stand]:
    intake = delivery.intake
    service = intake.case.service
    label = await configure_intake(delivery, peer)
    directory = delivery.directory
    home = tmp_path / "publisher"
    home.mkdir()
    base = delivery.plan.base
    settings = delivery.settings
    raw = event(
        repository={
            "id": LIVE.repository_id,
            "full_name": f"{LIVE.owner}/{LIVE.repository}",
        }
    )
    env = environment(raw) | {
        "KORA_TEAM_REPAIR_LABEL": label.model_dump_json(),
        "KORA_TEAM_REPAIR": settings,
    }
    local = checkout_simulation(directory, base, delivery.plan.path, home)
    async with running_app(home, local) as (host, publisher):
        plan = read_repair(
            settings,
            {"checkout": str(directory)},
            os.get_exec_path(),
            publication=json.dumps(
                {"target": LIVE.model_dump(mode="json"), "socket": str(publisher.path)}
            ),
            label=label.model_dump_json(),
        )
        async with intake.serve(plan) as site:
            transport = httpx.ASGITransport(app=site.apps.primary)
            first = await peer.handle(
                peer.directory,
                raw,
                env,
                transport=transport,
                delivery_clock=service.clock,
            )
            again = await peer.handle(
                peer.directory,
                raw,
                env | {"HTTP_X_GITHUB_DELIVERY": RELABEL},
                transport=transport,
                delivery_clock=service.clock,
            )
            assert first == again
            assert first.graph_version_id == intake.version
            async with service.database.read_snapshot() as reader:
                assert (
                    await reader.execute(select(run.c.idempotency_key))
                ).scalars().all() == [plan.key]
            attempt = await claim_repair(site, intake, first.run_id)
            review = await pending(attempt)
            item = review.item
            assert item.form["request"] == {
                key: str(value) for key, value in label.model_dump(mode="json").items()
            }
            bind_review(host, review, home)
            assert site.apps.deployment is not None
            team = site.apps.deployment.team_execution
            assert team is not None
            practice = Practice(
                tmp_path, directory, base, intake.params, plan, attempt, team
            )
            yield Stand(practice, host, review)


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_signed_label_to_approved_draft_uses_one_run_and_one_commit(
    submitted: Stand,
    tmp_path: Path,
) -> None:
    p, host = submitted.practice, submitted.remote
    assert isinstance(host, AppHost)
    item = submitted.review.item
    refused = await p.run.browser.post(
        f"{PUBLIC}/{item.id}/respond",
        headers=p.run.operator,
        json={"decision": "approve", "revision": submitted.review.revision},
    )
    assert refused.status_code == 403, refused.text
    assert not host.calls

    await submitted.decide("approve")
    await p.settle()
    await p.settle()
    result = await p.settle()
    page = await submitted.actions()
    receipt = await submitted.pilot_number(tmp_path, page)

    assert result == "succeeded"
    (draft,) = page.items
    assert draft.confirmed_draft
    assert receipt.returncode == 0, receipt.stderr
    assert receipt.stdout == f"{NUMBER}\n".encode()
    assert not receipt.stderr
    assert draft.bound_commit_sha == item.bound_commit_sha == host.head
    assert (
        draft.url == f"https://github.com/{LIVE.owner}/{LIVE.repository}/pull/{NUMBER}"
    )
    assert [path for path, _ in host.writes].count("/git/refs") == 1
    assert [payload["draft"] for path, payload in host.writes if path == "/pulls"] == [
        True
    ]
