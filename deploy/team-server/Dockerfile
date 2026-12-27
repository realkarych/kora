FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM node:24.24.0-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node
FROM ubuntu:24.04@sha256:73b999393d07f2bf65a40373778a44dc9a6d54ad7718d29247d8ff9413c4d6a8 AS ubuntu-base

ARG DEBIAN_FRONTEND=noninteractive
ENV UV_PYTHON=/opt/python/bin/python3.11 \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    test "$(uname -m)" = "x86_64"

ADD --checksum=sha256:b1b490d2bd4345cf064f50dbaca19ada9a98b226beb8f3c2a17d39196c1e080a \
    https://github.com/astral-sh/python-build-standalone/releases/download/20261211/cpython-3.11.18%2B20261211-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz \
    /tmp/cpython.tar.gz

RUN mkdir -p /opt/python && \
    tar -xzf /tmp/cpython.tar.gz --strip-components=1 -C /opt/python && \
    rm /tmp/cpython.tar.gz && \
    /opt/python/bin/python3.11 -c "import ctypes, sys; assert sys.implementation.name == 'cpython' and sys.version_info == (3, 11, 18, 'final', 0); libc = ctypes.CDLL('/usr/lib/x86_64-linux-gnu/libc.so.6'); ver = libc.gnu_get_libc_version; ver.argtypes = []; ver.restype = ctypes.c_char_p; assert ver() == b'2.39'" && \
    groupadd --gid 10001 --system kora && \
    useradd --uid 10001 --gid 10001 --system --no-create-home --home-dir /tmp --shell /usr/sbin/nologin kora

FROM ubuntu-base AS build-wheel
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=node /usr/local/bin/node /usr/local/bin/node

ADD --checksum=sha256:a53b536f534d100d1b1d7e7409495910bd52b2014a73156ae1dd463db8b61eaf \
    https://github.com/pnpm/pnpm/releases/download/v12.29.0/pnpm-linux-x64.tar.gz \
    /tmp/pnpm.tgz

RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential patch && \
    rm -rf /var/lib/apt/lists/* && \
    tar -xzf /tmp/pnpm.tgz -C /usr/local/bin pnpm && \
    rm /tmp/pnpm.tgz && \
    pnpm --version

WORKDIR /kora
ENV UV_CACHE_DIR=/tmp/uv-cache
COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --locked --no-build --no-install-project --group build --extra serve --extra team --extra postgres --extra s3 --extra cel
COPY web/package.json web/pnpm-workspace.yaml web/pnpm-lock.yaml web/.node-version web/
RUN pnpm --dir web install --frozen-lockfile
COPY web/ web/
COPY README.md LICENSE hatch_build.py ./
COPY src/ src/
RUN --network=none KORA_BUILD_OFFLINE=1 uv build --python /kora/.venv/bin/python --no-build-isolation --offline

FROM ubuntu-base AS server-deps
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /kora
ENV UV_CACHE_DIR=/tmp/uv-cache
COPY .python-version pyproject.toml uv.lock ./
COPY --from=build-wheel /tmp/uv-cache /tmp/uv-cache
COPY --from=build-wheel /kora/dist /tmp/dist
RUN --network=none uv sync --locked --offline --no-dev --no-build --no-install-project --extra serve --extra team --extra postgres --extra s3 --extra cel && \
    uv pip install --python /kora/.venv/bin/python --offline --no-deps /tmp/dist/*.whl && \
    rm -rf /tmp/dist /tmp/uv-cache

FROM ubuntu-base AS worker-deps
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /kora
ENV UV_CACHE_DIR=/tmp/uv-cache
COPY .python-version pyproject.toml uv.lock ./
COPY --from=build-wheel /tmp/uv-cache /tmp/uv-cache
COPY --from=build-wheel /kora/dist /tmp/dist
RUN --network=none uv sync --locked --offline --no-dev --no-build --no-install-project && \
    uv pip install --python /kora/.venv/bin/python --offline --no-deps /tmp/dist/*.whl && \
    rm -rf /tmp/dist /tmp/uv-cache

FROM ubuntu-base AS serve-team
WORKDIR /kora
COPY --from=server-deps /kora/.venv /kora/.venv
RUN install -d -m 0700 -o 10001 -g 10001 /staging /etc/kora/tls /etc/kora/oidc
COPY <<'PY' /kora/healthcheck.py
import os
import ssl
from urllib.parse import urlsplit

import httpx

origin = urlsplit(os.environ["KORA_TEAM_HTTPS_ORIGIN"])
listeners = [(8443, origin.hostname, origin.netloc)]
worker_port = os.environ.get("KORA_TEAM_WORKER_PORT")
if os.environ.get("KORA_TEAM_OIDC_ISSUER") and worker_port:
    listeners.append((int(worker_port), "serve-team", f"serve-team:{worker_port}"))

context = ssl.create_default_context(cafile="/etc/kora/tls/ca.crt")
context.hostname_checks_common_name = False
with httpx.Client(verify=context, trust_env=False, timeout=2) as client:
    for port, hostname, authority in listeners:
        response = client.get(
            f"https://127.0.0.1:{port}/healthz",
            headers={"Host": authority},
            extensions={"sni_hostname": hostname},
        )
        if response.status_code != 200 or response.json() != {"status": "ok"}:
            raise SystemExit(1)
PY
USER 10001:10001
ENV PATH="/kora/.venv/bin:${PATH}" \
    HOME=/tmp
EXPOSE 8443 8444
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=6 \
    CMD ["/kora/.venv/bin/python", "-I", "/kora/healthcheck.py"]
ENTRYPOINT ["kora"]
CMD ["serve-team", "--host", "0.0.0.0", "--port", "8443"]

FROM ubuntu-base AS worker
WORKDIR /kora
COPY --from=worker-deps /kora/.venv /kora/.venv
RUN apt-get update && \
    apt-get install -y --no-install-recommends git && \
    rm -rf /var/lib/apt/lists/* && \
    install -d -m 0700 -o 10001 -g 10001 /etc/kora/tls /worker /worker/tmp /worker/src/worktrees
USER 10001:10001
ENV PATH="/kora/.venv/bin:${PATH}" \
    HOME=/worker \
    TMPDIR=/worker/tmp
ENTRYPOINT ["kora"]
CMD ["worker"]
