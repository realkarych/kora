import ast
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, cast

from ruamel.yaml import YAML

from kora.api.team_admin_routes import INSTANCE_ADMIN_ENV
from kora.client.settings import CA_BUNDLE_VARIABLE, URL_VARIABLE
from kora.client.team_http_worker import WORKER_AUTH_VARIABLE
from kora.db.connection import DATABASE_URL_VARIABLE
from kora.standalone.team_http_worker_loop import (
    FORBIDDEN_WORKER_ENV,
    WORKER_DOMAIN_ENV,
    WORKER_ID_ENV,
    WORKER_INCARNATION_ENV,
    WORKER_RUNTIME_ENV,
    read_http_worker_settings,
)
from kora.standalone.team_server import (
    TEAM_GRAPH_PROTECTION_ENV,
    TEAM_NAMESPACE_ENV,
    TEAM_OIDC_AUTH_ENDPOINT_ENV,
    TEAM_OIDC_CLIENT_ID_ENV,
    TEAM_OIDC_EXCHANGE_ENDPOINT_ENV,
    TEAM_OIDC_ISSUER_ENV,
    TEAM_OIDC_PUBLIC_KEY_ENV,
    TEAM_ORIGIN_ENV,
    TEAM_STORE_PATCHES_ENV,
    TEAM_TLS_CERT_ENV,
    TEAM_TLS_KEY_ENV,
    TEAM_WORKER_DOMAIN_ENV,
    TEAM_WORKER_HARNESS_ENV,
    TEAM_WORKER_ID_ENV,
    TEAM_WORKER_INCARNATION_ENV,
    TEAM_WORKER_PORT_ENV,
    TEAM_WORKER_RUNTIME_ENV,
    read_team_server_settings,
)
from kora.standalone.team_storage import (
    S3_ACCESS_KEY_ENV,
    S3_ALLOW_HTTP_ENV,
    S3_BUCKET_ENV,
    S3_ENDPOINT_ENV,
    S3_REGION_ENV,
    S3_SIGNING_KEY_ENV,
    S3_STORE_ID_ENV,
    STORAGE_DIR_ENV,
    read_team_storage_settings,
)
from tests.support.https_fixture import create_authority

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy" / "team-server"
DOCKERFILE = DEPLOY_DIR / "Dockerfile"
DOCKERIGNORE = DEPLOY_DIR / "Dockerfile.dockerignore"
COMPOSE_FILE = DEPLOY_DIR / "docker-compose.yml"
ENV_EXAMPLE = DEPLOY_DIR / ".env.example"
README_FILE = DEPLOY_DIR / "README.md"
TEST_COMPOSE_FILE = REPO_ROOT / "deploy" / "team" / "compose.yaml"
TEST_DOCKERFILE = REPO_ROOT / "deploy" / "team" / "Dockerfile"
CONTAINED_PY = REPO_ROOT / "tests" / "plugins" / "harness" / "claude" / "contained.py"
ACQUIRE_PY = REPO_ROOT / "scripts" / "ci" / "acquire.py"

EXPECTED_SERVER_ENV = frozenset(
    {
        DATABASE_URL_VARIABLE,
        TEAM_NAMESPACE_ENV,
        STORAGE_DIR_ENV,
        S3_BUCKET_ENV,
        S3_ENDPOINT_ENV,
        S3_REGION_ENV,
        S3_ACCESS_KEY_ENV,
        S3_SIGNING_KEY_ENV,
        S3_STORE_ID_ENV,
        S3_ALLOW_HTTP_ENV,
        TEAM_ORIGIN_ENV,
        TEAM_STORE_PATCHES_ENV,
        TEAM_TLS_CERT_ENV,
        TEAM_TLS_KEY_ENV,
        TEAM_WORKER_PORT_ENV,
        TEAM_WORKER_ID_ENV,
        TEAM_WORKER_INCARNATION_ENV,
        TEAM_WORKER_DOMAIN_ENV,
        TEAM_WORKER_RUNTIME_ENV,
        TEAM_WORKER_HARNESS_ENV,
        INSTANCE_ADMIN_ENV,
    }
)
OPTIONAL_SERVER_GROUPS = frozenset(
    {
        TEAM_GRAPH_PROTECTION_ENV,
        TEAM_OIDC_ISSUER_ENV,
        TEAM_OIDC_CLIENT_ID_ENV,
        TEAM_OIDC_AUTH_ENDPOINT_ENV,
        TEAM_OIDC_EXCHANGE_ENDPOINT_ENV,
        TEAM_OIDC_PUBLIC_KEY_ENV,
    }
)
EXPECTED_WORKER_ENV = frozenset(
    {
        URL_VARIABLE,
        WORKER_AUTH_VARIABLE,
        WORKER_ID_ENV,
        WORKER_INCARNATION_ENV,
        "KORA_WORKER_HARNESS",
        "KORA_WORKER_STATE_DIR",
        WORKER_DOMAIN_ENV,
        WORKER_RUNTIME_ENV,
        CA_BUNDLE_VARIABLE,
    }
)
SECRET_ENV_KEYS = frozenset(
    {
        "POSTGRES_PASSWORD",
        "RUSTFS_ACCESS_KEY",
        "RUSTFS_SECRET_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        S3_ACCESS_KEY_ENV,
        S3_SIGNING_KEY_ENV,
        S3_STORE_ID_ENV,
        WORKER_AUTH_VARIABLE,
    }
)


def _as_mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, Mapping)
    result: dict[str, object] = {}
    for key, item in cast(Mapping[object, object], value).items():
        assert isinstance(key, str)
        result[key] = item
    return result


def _as_list(value: object) -> list[object]:
    assert isinstance(value, list)
    return list(cast(list[object], value))


class _YamlLoader(Protocol):
    def load(self, stream: str) -> object: ...


def _load_compose(path: Path) -> Mapping[str, object]:
    loader = cast(_YamlLoader, YAML(typ="safe"))
    loaded = loader.load(path.read_text(encoding="utf-8"))
    return _as_mapping(loaded)


def _parse_stages(dockerfile_text: str) -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in dockerfile_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^FROM\s+\S+\s+AS\s+(\S+)$", line)
        if match is not None:
            stage_name = match.group(1)
            current = stage_name
            stages[stage_name] = [line]
        elif current is not None:
            stages[current].append(line)
    return stages


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        assert sep == "="
        values[key] = value
    return values


def _extract_digest(text: str, prefix: str) -> str:
    match = re.search(rf"{re.escape(prefix)}@sha256:([a-f0-9]{{64}})", text)
    assert match is not None
    return match.group(1)


def test_dockerfile_matches_linux_serving_barrier_and_repo_pins() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    test_dockerfile = TEST_DOCKERFILE.read_text(encoding="utf-8")
    contained = CONTAINED_PY.read_text(encoding="utf-8")
    acquire = ACQUIRE_PY.read_text(encoding="utf-8")

    stages = _parse_stages(dockerfile)
    ubuntu_pin = re.search(r'ubuntu:24\.04@sha256:"\s+"([a-f0-9]{64})"', contained)
    python_pin = re.search(
        r'"cpython-3\.11\.18-x86_64-unknown-linux-gnu": python_archive\('
        r'\s*"3\.11\.18",\s*"x86_64-unknown-linux-gnu",\s*[\d_]+,\s*"([a-f0-9]{64})"',
        acquire,
    )

    assert ubuntu_pin is not None
    assert python_pin is not None
    assert f"ubuntu:24.04@sha256:{ubuntu_pin.group(1)}" in dockerfile
    assert f"ADD --checksum=sha256:{python_pin.group(1)}" in dockerfile
    assert "cpython-3.11.18%2B20261211-x86_64-unknown-linux-gnu" in dockerfile
    assert "sys.version_info == (3, 11, 18, 'final', 0)" in dockerfile
    assert "gnu_get_libc_version" in dockerfile
    assert "b'2.39'" in dockerfile
    assert "build-essential patch" in dockerfile
    assert 'test "$(uname -m)" = "x86_64"' in dockerfile
    assert _extract_digest(dockerfile, "ghcr.io/astral-sh/uv:0.13.15") == (
        _extract_digest(test_dockerfile, "ghcr.io/astral-sh/uv:0.13.15")
    )
    assert _extract_digest(dockerfile, "node:24.24.0-bookworm-slim") == (
        _extract_digest(test_dockerfile, "node:24.24.0-bookworm-slim")
    )
    assert "&& \\\n    --network=none" not in dockerfile
    assert {"serve-team", "worker", "server-deps", "worker-deps"} <= stages.keys()
    assert (
        "uv build --python /kora/.venv/bin/python --no-build-isolation --offline"
        in dockerfile
    )


def test_dockerfile_runtime_stages_are_non_root_lean_and_secret_free() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    dockerignore = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()

    stages = _parse_stages(dockerfile)
    server_stage = "\n".join(stages["serve-team"])
    worker_stage = "\n".join(stages["worker"])
    server_deps = "\n".join(stages["server-deps"])
    worker_deps = "\n".join(stages["worker-deps"])

    assert "USER 10001:10001" in server_stage
    assert "USER 10001:10001" in worker_stage
    assert "HEALTHCHECK" in server_stage
    assert 'ENTRYPOINT ["kora"]' in server_stage
    assert 'ENTRYPOINT ["kora"]' in worker_stage
    assert 'CMD ["serve-team"' in server_stage
    assert 'CMD ["worker"]' in worker_stage
    assert "EXPOSE 8443 8444" in server_stage
    assert "--extra serve --extra team --extra postgres --extra s3 --extra cel" in (
        server_deps
    )
    assert "--group build" not in server_deps
    for deps in (server_deps, worker_deps):
        assert "--no-dev" in deps
        assert (
            "uv pip install --python /kora/.venv/bin/python --offline --no-deps" in deps
        )
    assert "--extra" not in worker_deps
    assert "--extra" not in worker_stage
    assert "obstore" not in worker_stage
    assert "asyncpg" not in worker_stage
    for forbidden in ("COPY .env", "server.key", "BEGIN PRIVATE KEY", "COPY tests"):
        assert forbidden not in dockerfile
    assert dockerignore[0] == "**"
    assert all("!.env" not in line for line in dockerignore)
    assert all("!tls" not in line for line in dockerignore)
    src_index = dockerignore.index("!src/**")
    for pattern in ("**/*.key", "**/*.pem", "**/.env*"):
        assert dockerignore.index(pattern) > src_index


def test_compose_network_isolation_and_image_pins() -> None:
    compose = _load_compose(COMPOSE_FILE)
    test_compose = _load_compose(TEST_COMPOSE_FILE)

    services = _as_mapping(compose["services"])
    networks = _as_mapping(compose["networks"])
    test_services = _as_mapping(test_compose["services"])

    assert set(services) == {
        "postgres",
        "objects",
        "bucket-init",
        "serve-team",
        "worker",
    }
    assert _as_mapping(networks["data"])["internal"] is True
    assert _as_mapping(networks["worker"])["internal"] is True
    assert _as_list(_as_mapping(services["postgres"])["networks"]) == ["data"]
    assert _as_list(_as_mapping(services["objects"])["networks"]) == ["data"]
    assert _as_list(_as_mapping(services["bucket-init"])["networks"]) == ["data"]
    assert set(_as_list(_as_mapping(services["serve-team"])["networks"])) == {
        "data",
        "worker",
        "edge",
    }
    assert _as_list(_as_mapping(services["worker"])["networks"]) == ["worker"]
    for name in ("postgres", "objects", "bucket-init", "worker"):
        assert "ports" not in _as_mapping(services[name])
    server_ports = _as_list(_as_mapping(services["serve-team"])["ports"])
    assert server_ports == [
        "${KORA_TEAM_BIND_ADDRESS:-127.0.0.1}:${KORA_TEAM_HOST_PORT:-8443}:8443"
    ]
    for name in ("postgres", "objects"):
        assert (
            _as_mapping(services[name])["image"]
            == (_as_mapping(test_services[name])["image"])
        )
    assert (
        _as_mapping(services["bucket-init"])["image"]
        == (_as_mapping(test_services["bucket"])["image"])
    )
    bucket_env = _as_mapping(_as_mapping(services["bucket-init"])["environment"])
    assert bucket_env["AWS_ENDPOINT_URL"] == "http://objects:9000"


def test_compose_security_defaults_mounts_and_health_dependencies() -> None:
    compose = _load_compose(COMPOSE_FILE)
    services = _as_mapping(compose["services"])
    volumes = _as_mapping(compose["volumes"])

    server = _as_mapping(services["serve-team"])
    worker = _as_mapping(services["worker"])
    server_depends = _as_mapping(server["depends_on"])
    worker_depends = _as_mapping(worker["depends_on"])
    server_mounts = _as_list(server["volumes"])
    worker_mounts = _as_list(worker["volumes"])

    for name, raw_service in services.items():
        service = _as_mapping(raw_service)
        assert service["restart"] == "no", name
        assert _as_list(service["cap_drop"]) == ["ALL"], name
        assert _as_list(service["security_opt"]) == ["no-new-privileges:true"], name
    assert server["read_only"] is True
    assert worker["read_only"] is True
    assert server["user"] == "10001:10001"
    assert worker["user"] == "10001:10001"
    assert "worker_state" in volumes
    assert "worker_state:/worker" in worker_mounts
    assert "staging_data" in volumes
    assert "staging_data:/staging" in server_mounts
    for mount in (*server_mounts, *worker_mounts):
        if isinstance(mount, Mapping):
            assert _as_mapping(cast(object, mount))["read_only"] is True
    assert "tmpfs" in server
    assert all("/staging" not in str(item) for item in _as_list(server["tmpfs"]))
    assert "tmpfs" in worker
    assert _as_mapping(server_depends["postgres"])["condition"] == "service_healthy"
    assert _as_mapping(server_depends["objects"])["condition"] == "service_healthy"
    assert _as_mapping(server_depends["bucket-init"])["condition"] == (
        "service_completed_successfully"
    )
    assert _as_mapping(worker_depends["serve-team"])["condition"] == "service_healthy"
    assert "healthcheck" in _as_mapping(services["postgres"])
    assert "healthcheck" in _as_mapping(services["objects"])
    assert "healthcheck" in server


def test_server_image_and_compose_use_the_same_probe_and_read_only_ca() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    services = _as_mapping(_load_compose(COMPOSE_FILE)["services"])
    server = _as_mapping(services["serve-team"])
    worker = _as_mapping(services["worker"])
    ca_mount = {
        "type": "bind",
        "source": "${KORA_CA_BUNDLE_HOST_PATH:?}",
        "target": "/etc/kora/tls/ca.crt",
        "read_only": True,
    }

    stage = _parse_stages(dockerfile)["serve-team"]
    command = _as_list(_as_mapping(server["healthcheck"])["test"])
    server_mounts = _as_list(server["volumes"])
    worker_mounts = _as_list(worker["volumes"])

    assert command == ["CMD", "/kora/.venv/bin/python", "-I", "/kora/healthcheck.py"]
    assert f"CMD {json.dumps(command[1:])}" in stage
    assert "COPY <<'PY' /kora/healthcheck.py" in stage
    assert ca_mount in server_mounts
    assert ca_mount in worker_mounts


def test_healthcheck_verifies_https_for_each_configured_listener() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    services = _as_mapping(_load_compose(COMPOSE_FILE)["services"])
    server = _as_mapping(services["serve-team"])
    environment = _as_mapping(server["environment"])

    probe = dockerfile.split("COPY <<'PY' /kora/healthcheck.py\n", 1)[1].split(
        "\nPY\n", 1
    )[0]
    requests = [
        node
        for node in ast.walk(ast.parse(probe))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "client.get"
    ]

    assert len(requests) == 1
    assert environment[TEAM_ORIGIN_ENV] == "${KORA_TEAM_HTTPS_ORIGIN:?}"
    assert environment[TEAM_WORKER_PORT_ENV] == "8444"
    assert f'urlsplit(os.environ["{TEAM_ORIGIN_ENV}"])' in probe
    assert "(8443, origin.hostname, origin.netloc)" in probe
    assert f'worker_port = os.environ.get("{TEAM_WORKER_PORT_ENV}")' in probe
    assert f'if os.environ.get("{TEAM_OIDC_ISSUER_ENV}") and worker_port:' in probe
    assert '(int(worker_port), "serve-team", f"serve-team:{worker_port}")' in probe
    assert 'ssl.create_default_context(cafile="/etc/kora/tls/ca.crt")' in probe
    assert "context.hostname_checks_common_name = False" in probe
    assert "verify=context, trust_env=False" in probe
    assert 'f"https://127.0.0.1:{port}/healthz"' in probe
    assert 'headers={"Host": authority}' in probe
    assert 'extensions={"sni_hostname": hostname}' in probe
    assert 'response.status_code != 200 or response.json() != {"status": "ok"}' in probe
    assert "raise SystemExit(1)" in probe
    for bypass in ("CERT_NONE", "check_hostname = False", "verify=False", "http://"):
        assert bypass not in probe


def test_compose_env_vars_match_readers_and_isolate_worker_secrets(
    tmp_path: Path,
) -> None:
    compose = _load_compose(COMPOSE_FILE)
    services = _as_mapping(compose["services"])
    server_env = _as_mapping(_as_mapping(services["serve-team"])["environment"])
    worker_env = _as_mapping(_as_mapping(services["worker"])["environment"])
    env_example = _parse_env_file(ENV_EXAMPLE)
    cert_file = tmp_path / "server.crt"
    key_file = tmp_path / "server.key"
    ca_file = create_authority(tmp_path).bundle
    staging_dir = tmp_path / "staging"
    cert_file.write_text("placeholder-cert", encoding="utf-8")
    key_file.write_text("placeholder-key", encoding="utf-8")
    staging_dir.mkdir()

    resolved_server_env = {
        DATABASE_URL_VARIABLE: "postgresql+asyncpg://kora:fixture@postgres:5432/kora",
        TEAM_NAMESPACE_ENV: "default",
        STORAGE_DIR_ENV: str(staging_dir),
        S3_BUCKET_ENV: "artifacts",
        S3_ENDPOINT_ENV: "http://objects:9000",
        S3_REGION_ENV: "us-east-1",
        S3_ACCESS_KEY_ENV: "fixture-access-id",
        S3_SIGNING_KEY_ENV: "fixture-secret-value",
        S3_STORE_ID_ENV: "a" * 64,
        S3_ALLOW_HTTP_ENV: "1",
        TEAM_ORIGIN_ENV: "https://team.example.invalid:8443",
        TEAM_STORE_PATCHES_ENV: env_example[TEAM_STORE_PATCHES_ENV],
        TEAM_TLS_CERT_ENV: str(cert_file),
        TEAM_TLS_KEY_ENV: str(key_file),
        TEAM_WORKER_PORT_ENV: "8444",
        INSTANCE_ADMIN_ENV: "",
        TEAM_WORKER_ID_ENV: "worker-1",
        TEAM_WORKER_DOMAIN_ENV: "domain_example",
        TEAM_WORKER_INCARNATION_ENV: "incarnation-1",
        TEAM_WORKER_RUNTIME_ENV: "local",
        TEAM_WORKER_HARNESS_ENV: "codex",
    }
    resolved_worker_env = {
        URL_VARIABLE: "https://serve-team:8443",
        WORKER_AUTH_VARIABLE: "tok_" + "b" * 32,
        WORKER_ID_ENV: "worker-1",
        WORKER_INCARNATION_ENV: "incarnation-1",
        WORKER_DOMAIN_ENV: "domain_example",
        WORKER_RUNTIME_ENV: "local",
        CA_BUNDLE_VARIABLE: str(ca_file),
    }
    server_command = [
        str(part) for part in _as_list(_as_mapping(services["serve-team"])["command"])
    ]
    server_host = server_command[server_command.index("--host") + 1]
    server_port = int(server_command[server_command.index("--port") + 1])
    server_worker_port = int(server_command[server_command.index("--worker-port") + 1])
    server_settings = read_team_server_settings(
        resolved_server_env,
        host=server_host,
        port=server_port,
    )
    storage_settings = read_team_storage_settings(resolved_server_env)
    worker_settings = read_http_worker_settings(resolved_worker_env)

    assert set(server_env) == EXPECTED_SERVER_ENV
    assert env_example[TEAM_STORE_PATCHES_ENV] == "0"
    assert server_env[TEAM_STORE_PATCHES_ENV] == "${KORA_TEAM_STORE_PATCHES:-0}"
    assert TEAM_STORE_PATCHES_ENV not in worker_env
    assert not server_settings.store_patches
    assert set(server_env).isdisjoint(OPTIONAL_SERVER_GROUPS)
    assert server_settings.protection is None
    assert TEAM_GRAPH_PROTECTION_ENV not in env_example
    assert set(worker_env) == EXPECTED_WORKER_ENV
    assert set(worker_env).isdisjoint(FORBIDDEN_WORKER_ENV)
    assert set(worker_env).isdisjoint(OPTIONAL_SERVER_GROUPS)
    for key in worker_env:
        assert not key.startswith(("KORA_DATABASE_", "KORA_TEAM_S3_", "AWS_"))
        assert not key.startswith("POSTGRES_")
    assert server_settings.worker_port == server_worker_port == 8444
    binding = server_settings.worker_binding
    assert binding is not None
    assert binding.worker_id == worker_settings.worker_id
    assert binding.incarnation_id == worker_settings.incarnation_id
    assert binding.execution_domain_id == worker_settings.execution_domain_id
    assert binding.runtime == worker_settings.runtime
    assert binding.harness == env_example["KORA_WORKER_HARNESS"]
    for name in ("ID", "INCARNATION_ID", "EXECUTION_DOMAIN_ID", "RUNTIME", "HARNESS"):
        assert (
            server_env["KORA_TEAM_WORKER_" + name] == worker_env["KORA_WORKER_" + name]
        )
    assert worker_env[URL_VARIABLE] == "${KORA_URL:-https://serve-team:8443}"
    assert storage_settings.s3 is not None
    assert worker_settings.origin == "https://serve-team:8443"
    assert worker_settings.ca_bundle == ca_file
    for raw_service in services.values():
        env_map = _as_mapping(_as_mapping(raw_service)["environment"])
        for key, value in env_map.items():
            if key in SECRET_ENV_KEYS:
                assert isinstance(value, str)
                assert ":?" in value, key
    for key in (
        "POSTGRES_PASSWORD",
        S3_ACCESS_KEY_ENV,
        S3_SIGNING_KEY_ENV,
        S3_STORE_ID_ENV,
        WORKER_AUTH_VARIABLE,
    ):
        assert env_example[key].startswith("replace-with-")


def test_readme_env_vars_and_cli_commands_match_source() -> None:
    readme = README_FILE.read_text(encoding="utf-8")
    compose = _load_compose(COMPOSE_FILE)
    services = _as_mapping(compose["services"])
    server_command = [
        str(part) for part in _as_list(_as_mapping(services["serve-team"])["command"])
    ]
    worker_command = [
        str(part) for part in _as_list(_as_mapping(services["worker"])["command"])
    ]
    known_env = (
        EXPECTED_SERVER_ENV
        | OPTIONAL_SERVER_GROUPS
        | EXPECTED_WORKER_ENV
        | FORBIDDEN_WORKER_ENV
        | {
            "KORA_CA_BUNDLE_HOST_PATH",
            "KORA_WORKER_MACHINE_ID_HOST_PATH",
            "KORA_WORKER_AGENT_DIR",
            "KORA_TEAM_DOCKER_CONFIG",
            "KORA_TEAM_REPOSITORIES",
            "KORA_TEAM_WEBHOOK_SECRETS",
        }
    )

    documented_env = set(re.findall(r"\bKORA_[A-Z0-9_]+(?<![_*])\b", readme))
    oidc_constants = {
        TEAM_OIDC_ISSUER_ENV,
        TEAM_OIDC_CLIENT_ID_ENV,
        TEAM_OIDC_AUTH_ENDPOINT_ENV,
        TEAM_OIDC_EXCHANGE_ENDPOINT_ENV,
        TEAM_OIDC_PUBLIC_KEY_ENV,
    }
    server_flags = {item for item in server_command if item.startswith("--")}
    worker_flags = {item for item in worker_command if item.startswith("--")}

    assert documented_env
    assert documented_env <= known_env
    assert TEAM_GRAPH_PROTECTION_ENV in documented_env
    assert "KORA_CA_BUNDLE_HOST_PATH" in documented_env
    assert "GET /healthz" in readme
    assert oidc_constants <= documented_env
    assert TEAM_OIDC_EXCHANGE_ENDPOINT_ENV == "KORA_TEAM_OIDC_TOKEN_ENDPOINT"
    assert "kora database" not in readme
    assert "--entrypoint kora" not in readme
    assert "serve-team db upgrade" in readme
    assert "serve-team db bootstrap-team" in readme
    assert "serve-team db issue-worker-token" in readme
    assert "kora db issue-worker-token" in readme
    assert server_command[0] == "serve-team"
    assert server_flags == {"--host", "--port", "--worker-port", "--namespace"}
    assert worker_command[0] == "worker"
    assert worker_flags == {
        "--url",
        "--worker-id",
        "--execution-domain-id",
        "--runtime",
        "--ca-bundle",
    }
