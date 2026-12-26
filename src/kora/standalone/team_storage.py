import re
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from kora.models.worker_claims import WorkerClaim
from kora.observability import ProcessDiagnostics, SecretAdmissionError
from kora.protocols.common import ProtocolContext
from kora.protocols.storage_models import ContentRef, StorageIdentity
from kora.standalone.agent_artifacts import AgentArtifactError, AgentArtifacts

if TYPE_CHECKING:
    from kora.plugins.storage.s3_objects import S3Objects

STORAGE_DIR_ENV: Final = "KORA_TEAM_STORAGE_DIR"
S3_BUCKET_ENV: Final = "KORA_TEAM_S3_BUCKET"
S3_ENDPOINT_ENV: Final = "KORA_TEAM_S3_ENDPOINT"
S3_REGION_ENV: Final = "KORA_TEAM_S3_REGION"
S3_ACCESS_KEY_ENV: Final = "KORA_TEAM_S3_ACCESS_KEY_ID"
S3_SIGNING_KEY_ENV: Final = "KORA_TEAM_S3_SECRET_ACCESS_KEY"
S3_STORE_ID_ENV: Final = "KORA_TEAM_S3_STORE_ID"
S3_ALLOW_HTTP_ENV: Final = "KORA_TEAM_S3_ALLOW_HTTP"

_STORE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-f0-9]{64}")
_BUCKET_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
)
_REGION_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z0-9-]{2,64}")


class TeamStorageConfigError(ValueError):
    """Raised when server-side team artifact storage configuration is invalid."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True, repr=False)
class TeamS3Settings:
    """Validated S3 object storage settings held exclusively by the team server."""

    bucket: str
    endpoint: str
    region: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    store_id: str
    allow_http: bool = False


@dataclass(frozen=True, slots=True)
class TeamStorageSettings:
    """Validated storage settings for local or versioned S3 team artifact storage."""

    staging_dir: Path
    s3: TeamS3Settings | None = None


def _validate_endpoint(value: str, *, allow_http: bool) -> str:
    if (
        not value
        or len(value) > 2048
        or not value.isascii()
        or not value.isprintable()
        or any(char in value for char in "?#\\ ")
    ):
        raise TeamStorageConfigError("invalid_s3_endpoint")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise TeamStorageConfigError("invalid_s3_endpoint") from None
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if (
        parsed.scheme not in allowed_schemes
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
        or parsed.netloc.endswith(":")
    ):
        raise TeamStorageConfigError("invalid_s3_endpoint")
    return value


def read_team_storage_settings(environment: Mapping[str, str]) -> TeamStorageSettings:
    """Parse and validate server-side storage settings from environment variables."""
    raw_dir = environment.get(STORAGE_DIR_ENV)
    if not raw_dir:
        raise TeamStorageConfigError("missing_storage_dir")
    staging_dir = Path(raw_dir)
    if not staging_dir.is_absolute():
        raise TeamStorageConfigError("invalid_storage_dir")

    s3_keys = (
        S3_BUCKET_ENV,
        S3_ENDPOINT_ENV,
        S3_REGION_ENV,
        S3_ACCESS_KEY_ENV,
        S3_SIGNING_KEY_ENV,
        S3_STORE_ID_ENV,
        S3_ALLOW_HTTP_ENV,
    )
    if not any(key in environment for key in s3_keys):
        return TeamStorageSettings(staging_dir=staging_dir, s3=None)

    raw_allow_http = environment.get(S3_ALLOW_HTTP_ENV, "0")
    if raw_allow_http not in ("0", "1"):
        raise TeamStorageConfigError("invalid_s3_allow_http")
    allow_http = raw_allow_http == "1"

    bucket = environment.get(S3_BUCKET_ENV, "")
    endpoint = environment.get(S3_ENDPOINT_ENV, "")
    region = environment.get(S3_REGION_ENV, "us-east-1")
    access_key = environment.get(S3_ACCESS_KEY_ENV, "")
    secret_key = environment.get(S3_SIGNING_KEY_ENV, "")
    store_id = environment.get(S3_STORE_ID_ENV, "")

    if not all((bucket, endpoint, access_key, secret_key, store_id)):
        raise TeamStorageConfigError("incomplete_s3_configuration")
    if _BUCKET_PATTERN.fullmatch(bucket) is None:
        raise TeamStorageConfigError("invalid_s3_bucket")
    if _REGION_PATTERN.fullmatch(region) is None:
        raise TeamStorageConfigError("invalid_s3_region")
    if _STORE_ID_PATTERN.fullmatch(store_id) is None:
        raise TeamStorageConfigError("invalid_s3_store_id")
    checked_endpoint = _validate_endpoint(endpoint, allow_http=allow_http)

    return TeamStorageSettings(
        staging_dir=staging_dir,
        s3=TeamS3Settings(
            bucket=bucket,
            endpoint=checked_endpoint,
            region=region,
            access_key_id=access_key,
            secret_access_key=secret_key,
            store_id=store_id,
            allow_http=allow_http,
        ),
    )


class S3AgentArtifacts(AgentArtifacts):
    """Stage artifacts locally and persist/read them via version-pinned S3 objects."""

    def __init__(self, staging_dir: Path, objects: "S3Objects") -> None:
        super().__init__(staging_dir)
        self.objects = objects

    async def _publish(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        name: str,
        contract: str,
        payload: bytes,
    ) -> ContentRef:
        source = await super()._publish(ctx, claim, name, contract, payload)
        return await self.objects.copy(ctx, source, payload)

    async def trace_range(
        self, ctx: ProtocolContext, content: ContentRef, offset: int, length: int
    ) -> bytes:
        return await self.objects.read_range(ctx, content, offset, length)

    async def _content(
        self, ctx: ProtocolContext, content: ContentRef, size: int, payload_digest: str
    ) -> bytes:
        if (
            content.total_size != size
            or content.address.payload_digest != "sha256:" + payload_digest
        ):
            raise AgentArtifactError()
        return await self.objects.read(ctx, content)


def open_team_artifacts(
    settings: TeamStorageSettings,
    namespace_id: str,
    diagnostics: ProcessDiagnostics,
    resources: ExitStack,
) -> AgentArtifacts:
    """Construct server-side artifact storage and register any S3 secrets."""
    if settings.s3 is None:
        return AgentArtifacts(settings.staging_dir)
    s3 = settings.s3
    try:
        resources.callback(diagnostics.register_secret(s3.access_key_id).release)
        resources.callback(diagnostics.register_secret(s3.secret_access_key).release)
    except SecretAdmissionError:
        raise TeamStorageConfigError("invalid_s3_credentials") from None
    try:
        from obstore.store import S3Store

        from kora.plugins.storage.s3_objects import S3Objects
    except ImportError:
        raise TeamStorageConfigError("s3_extra_unavailable") from None
    store = S3Store(
        s3.bucket,
        endpoint=s3.endpoint,
        region=s3.region,
        access_key_id=s3.access_key_id,
        secret_access_key=s3.secret_access_key,
        conditional_put="etag",
        client_options={"allow_http": True, "timeout": "10s"}
        if s3.allow_http
        else {"timeout": "10s"},
        retry_config={"max_retries": 0},
    )
    objects = S3Objects(
        store,
        StorageIdentity(version=1, store_id=s3.store_id),
        namespace_id,
    )
    return S3AgentArtifacts(settings.staging_dir, objects)
