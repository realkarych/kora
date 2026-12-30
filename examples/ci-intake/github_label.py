import asyncio
import base64
import hmac
import json
import os
import ssl
import sys
from collections.abc import Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

import certifi
import httpx
from pydantic import MISSING, Field, StrictInt, StrictStr

from kora.db.identifiers import is_identifier
from kora.ir.json import JsonObject, JsonObjectField, JsonValue
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import (
    canonical_bytes,
    decode_strict_json,
    lexical_depth_valid,
    parameter_float,
    refuse_constant,
    unique_object,
    valid_scalars,
)
from kora.models.runs import AcceptedRun
from kora.models.webhooks import WebhookTarget
from kora.plugins.secrets.file import read_file
from kora.plugins.vcs.git import github_app, github_http
from kora.plugins.vcs.git.github_model import (
    API_ORIGIN,
    LOGIN,
    MAX_HOST_ID,
    OBJECT_NAME,
    HostId,
    bound_id,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.errors import KoraProtocolError
from kora.protocols.secret_value import MAX_TRANSFER_BYTES
from kora.protocols.time import Clock, SystemClock
from kora.standalone.local_repair import RepairLabel, label_delivery, read_label

sys.path.insert(0, str(Path(__file__).resolve().parent))
from label import params, repair

sys.path.pop(0)

PROJECT = Path(__file__).resolve().parents[2]
LIMIT = 256 * 1024
DELIVERY_SECONDS = 25.0
READ: JsonObject = {"metadata": "read", "actions": "read", "issues": "read"}
Exchange = Callable[
    [str, ssl.SSLContext, str], AbstractAsyncContextManager[github_http.GitHubExchange]
]


class Product(WebhookTarget):
    job: StrictStr
    params: JsonObjectField = Field(repr=False)

    @property
    def hook(self) -> str:
        return f"/api/v1/hooks/{self.namespace}/{self.graph}/{self.trigger_name}"


class Settings(BoundaryModel):
    owner: StrictStr
    repository: StrictStr
    app_id: HostId
    client_id: StrictStr
    installation_id: HostId
    port: Annotated[StrictInt, Field(ge=1, le=65535)]
    product: Product | MISSING = MISSING


def private(directory: Path, name: str) -> str:
    value = read_file(str(directory), name)
    if not isinstance(value, str) or not value:
        raise ValueError("delivery_refused")
    return value


def read_settings(directory: Path) -> Settings:
    raw = private(directory, "settings.json")
    if not lexical_depth_valid(raw.encode(), 32):
        raise ValueError("delivery_refused")
    value: object = json.loads(
        raw,
        object_pairs_hook=unique_object,
        parse_constant=refuse_constant,
        parse_float=parameter_float,
    )
    if not valid_scalars(value):
        raise ValueError("delivery_refused")
    return Settings.model_validate(value)


def fields(value: JsonValue, **expected: JsonValue) -> JsonObject:
    if not isinstance(value, dict) or any(
        key not in value or not same_descriptor(value[key], item)
        for key, item in expected.items()
    ):
        raise ValueError("delivery_refused")
    return value


def record(raw: bytes, limit: int = 16_384) -> JsonObject:
    item = decode_strict_json(raw, limit, 32)
    if not isinstance(item, dict):
        raise ValueError("delivery_refused")
    return item


def issue_fields(value: JsonValue, label: RepairLabel) -> JsonObject:
    issue = fields(value, id=label.issue_id, number=label.issue_number, state="open")
    if "pull_request" in issue:
        raise ValueError("delivery_refused")
    return issue


def verify_event(
    raw: bytes,
    env: Mapping[str, str],
    secret: str,
    config: Settings,
    label: RepairLabel,
) -> tuple[str, int]:
    signature = env.get("HTTP_X_HUB_SIGNATURE_256", "")
    delivery = env.get("HTTP_X_GITHUB_DELIVERY", "")
    if (
        env.get("HTTP_X_GITHUB_EVENT") != "issues"
        or len(raw) > LIMIT
        or len(secret.encode()) < 32
        or not signature.isascii()
        or not hmac.compare_digest(
            signature, "sha256=" + hmac.digest(secret.encode(), raw, "sha256").hex()
        )
        or len(delivery) != 36
        or not UUID(delivery).int
        or str(UUID(delivery)) != delivery
    ):
        raise ValueError("delivery_refused")
    event = fields(record(raw, LIMIT), action="labeled")
    installation = fields(event.get("installation"), id=config.installation_id)
    if "app_id" in installation:
        fields(installation, app_id=config.app_id)
    fields(
        event.get("repository"),
        id=label.repository_id,
        full_name=f"{config.owner}/{config.repository}",
    )
    sender = fields(event.get("sender"), id=label.sender_id, type="User")
    login = sender.get("login")
    issue_fields(event.get("issue"), label)
    tag = fields(event.get("label"), name="kora-fix")
    tag_id = bound_id(tag.get("id"), MAX_HOST_ID)
    if (
        not isinstance(login, str)
        or not LOGIN.fullmatch(login)
        or "[" in login
        or tag_id is None
    ):
        raise ValueError("delivery_refused")
    return login, tag_id


def response(result: github_http.HostResponse, status: int = 200) -> JsonObject:
    if result.has_link:
        raise ValueError("delivery_refused")
    return github_app.response_object(result, status)


async def mint(
    config: Settings, repo_id: int, pem: str, tls: ssl.SSLContext, exchange: Exchange
) -> str:
    jwt = github_app.assertion(pem, config.client_id, datetime.now(UTC))
    path = f"/app/installations/{config.installation_id}"
    async with exchange(API_ORIGIN, tls, jwt) as api:
        fields(
            response(await api.get("/app")),
            id=config.app_id,
            client_id=config.client_id,
            permissions=READ,
        )
        install = fields(
            response(await api.get(path)),
            id=config.installation_id,
            app_id=config.app_id,
            permissions=READ,
            repository_selection="selected",
            suspended_at=None,
        )
        if install.get("target_type") not in ("User", "Organization"):
            raise ValueError("delivery_refused")
        fields(install.get("account"), login=config.owner)
        minted = response(
            await api.post(
                path + "/access_tokens",
                {"repository_ids": [repo_id], "permissions": READ},
            ),
            201,
        )
    fields(minted, permissions=READ)
    token = minted.get("token")
    github_app.valid_expiry(minted.get("expires_at"), datetime.now(UTC))
    if (
        minted.get("repository_selection", "selected") != "selected"
        or "repositories" in minted
        and not github_app.exact_repository(minted["repositories"], repo_id)
        or not isinstance(token, str)
        or len(token) > MAX_TRANSFER_BYTES
        or not github_app.INSTALLATION_TOKEN.fullmatch(token)
    ):
        raise ValueError("delivery_refused")
    return token


async def confirm(
    api: github_http.GitHubExchange,
    config: Settings,
    label: RepairLabel,
    login: str,
    tag_id: int,
    base: str,
    job_name: str,
) -> None:
    full_name = f"{config.owner}/{config.repository}"
    repo = "/repos/" + full_name
    visible = response(await api.get("/installation/repositories", {"per_page": "2"}))
    fields(visible, total_count=1)
    if not github_app.exact_repository(
        visible.get("repositories"), label.repository_id
    ):
        raise ValueError("delivery_refused")
    fields(response(await api.get(repo)), id=label.repository_id, full_name=full_name)
    run = repo + f"/actions/runs/{label.run_id}"
    failure: JsonObject = {
        "status": "completed",
        "conclusion": "failure",
        "head_sha": base,
    }
    current = fields(
        response(await api.get(run)),
        id=label.run_id,
        run_attempt=label.attempt,
        **failure,
    )
    for key in ("repository", "head_repository"):
        fields(current.get(key), id=label.repository_id, full_name=full_name)
    jobs = response(
        await api.get(run + f"/attempts/{label.attempt}/jobs", {"per_page": "100"})
    )
    items = jobs.get("jobs")
    if not isinstance(items, list) or len(items) > 100:
        raise ValueError("delivery_refused")
    fields(jobs, total_count=len(items))
    matches = [item for item in items if fields(item).get("name") == job_name]
    if len(matches) != 1:
        raise ValueError("delivery_refused")
    job = fields(matches[0], run_id=label.run_id, **failure)
    if "run_attempt" in job:
        fields(job, run_attempt=label.attempt)
    issue = issue_fields(
        response(await api.get(repo + f"/issues/{label.issue_number}")), label
    )
    tags = issue.get("labels")
    if not isinstance(tags, list) or not any(
        isinstance(tag, dict)
        and tag.get("name") == "kora-fix"
        and same_descriptor(tag.get("id"), tag_id)
        for tag in tags
    ):
        raise ValueError("delivery_refused")
    access = response(await api.get(repo + f"/collaborators/{login}/permission"))
    user = fields(access.get("user"), id=label.sender_id, login=login, type="User")
    if access.get("permission") not in ("write", "admin"):
        raise ValueError("delivery_refused")
    if "permissions" in user:
        fields(user["permissions"], push=True)


async def send(
    port: int,
    tls: ssl.SSLContext,
    secret: bytes,
    delivery: str,
    version: str,
    product: Product,
    transport: httpx.ASGITransport | None,
    clock: Clock,
) -> AcceptedRun:
    body = canonical_bytes(product.params)
    stamp = str(int(clock.now().timestamp()))
    signed = f"{delivery}.{stamp}.".encode() + body
    signature = base64.b64encode(hmac.digest(secret, signed, "sha256")).decode()
    headers = {
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
        "webhook-id": delivery,
        "webhook-timestamp": stamp,
        "webhook-signature": "v1," + signature,
    }
    async with (
        httpx.AsyncClient(
            verify=tls,
            timeout=DELIVERY_SECONDS,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        ) as client,
        client.stream(
            "POST",
            f"https://127.0.0.1:{port}{product.hook}",
            content=body,
            headers=headers,
        ) as result,
    ):
        if result.status_code not in (200, 201) or "content-encoding" in result.headers:
            raise ValueError("delivery_refused")
        payload = bytearray()
        async for chunk in result.aiter_bytes():
            if len(payload) + len(chunk) > 16_384:
                raise ValueError("delivery_refused")
            payload.extend(chunk)
    receipt = AcceptedRun.model_validate(record(bytes(payload)))
    if receipt.graph_version_id != version or not is_identifier(receipt.run_id[4:]):
        raise ValueError("delivery_refused")
    return receipt


def handle(
    directory: Path,
    raw: bytes,
    env: Mapping[str, str],
    *,
    transport: httpx.ASGITransport | None = None,
    exchange: Exchange = github_http.github_exchange,
    delivery_clock: Clock | None = None,
) -> Coroutine[None, None, AcceptedRun]:
    if (
        not directory.is_absolute()
        or Path(os.path.realpath(directory, strict=True)) != directory
        or directory.is_relative_to(PROJECT)
    ):
        raise ValueError("delivery_refused")
    config = read_settings(directory)
    label = read_label(env.get("KORA_TEAM_REPAIR_LABEL", ""))
    settings = record(env.get("KORA_TEAM_REPAIR", "").encode())
    version, base, key = repair(settings, label)
    product = config.product
    if (
        not LOGIN.fullmatch(config.owner)
        or "[" in config.owner
        or not OBJECT_NAME.fullmatch(config.repository)
        or config.repository in (".", "..")
        or not github_app.CLIENT_ID.fullmatch(config.client_id)
        or ("intake" in settings) != (product is not MISSING)
    ):
        raise ValueError("delivery_refused")
    login, tag_id = verify_event(
        raw, env, private(directory, "GITHUB_WEBHOOK"), config, label
    )
    if product is MISSING:
        product = Product(
            namespace="default",
            graph="review_checkout_repair",
            trigger_name="checkout_issue",
            job="e2e-checkout",
            params=JsonObjectField(params()),
        )
    if not product.job.strip() or not product.job.isprintable():
        raise ValueError("delivery_refused")
    encoded = private(directory, "WEBHOOK_" + label.binding_id)
    secret = base64.b64decode(encoded.removeprefix("whsec_"), validate=True)
    if (
        not 24 <= len(secret) <= 64
        or "whsec_" + base64.b64encode(secret).decode() != encoded
    ):
        raise ValueError("delivery_refused")
    team = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    team.load_verify_locations(cadata=private(directory, "TEAM_CA"))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(certifi.where())

    async def forward() -> AcceptedRun:
        async with asyncio.timeout(DELIVERY_SECONDS):
            token = await mint(
                config,
                label.repository_id,
                private(directory, "GITHUB_KEY"),
                tls,
                exchange,
            )
            async with exchange(API_ORIGIN, tls, token) as api:
                await confirm(api, config, label, login, tag_id, base, product.job)
            return await send(
                config.port,
                team,
                secret,
                label_delivery(key, label),
                version,
                product,
                transport,
                delivery_clock if delivery_clock is not None else SystemClock(),
            )

    return forward()


def refusal_message(settings: str) -> str:
    try:
        repair(record(settings.encode()))
    except ValueError:
        return "Cannot confirm the repair delivery."
    return "Cannot confirm the checkout repair delivery."


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: github_label.py PRIVATE_DIRECTORY")
    try:
        receipt = asyncio.run(
            handle(Path(sys.argv[1]), sys.stdin.buffer.read(LIMIT + 1), os.environ)
        )
        sys.stdout.write(receipt.model_dump_json() + "\n")
    except (
        ValueError,
        OSError,
        KoraProtocolError,
        github_http.GitHubTransportError,
        httpx.HTTPError,
    ):
        raise SystemExit(
            refusal_message(os.environ.get("KORA_TEAM_REPAIR", ""))
        ) from None
