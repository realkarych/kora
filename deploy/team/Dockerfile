FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM node:24.24.0-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node
FROM python:3.11.18-bookworm@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149 AS base
FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /kora
COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --locked --no-build --no-install-project --group build --extra postgres --extra cel --extra team --extra s3
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        amd64) arch=x64 digest=a53b536f534d100d1b1d7e7409495910bd52b2014a73156ae1dd463db8b61eaf ;; \
        arm64) arch=arm64 digest=62da1af9a1f23233c9871b5501cfc5ba380d985f9e584018871314d7359780e2 ;; \
        *) exit 1 ;; esac && \
    curl -fsSL "https://github.com/pnpm/pnpm/releases/download/v12.29.0/pnpm-linux-$arch.tar.gz" -o pnpm.tgz && \
    echo "$digest  pnpm.tgz" | sha256sum --check && \
    tar -xzf pnpm.tgz -C /usr/local/bin pnpm && pnpm --version
COPY web/package.json web/pnpm-workspace.yaml web/pnpm-lock.yaml web/.node-version web/
RUN pnpm --dir web install --frozen-lockfile
COPY web/ web/
COPY README.md LICENSE hatch_build.py ./
COPY src/ src/
RUN --network=none KORA_BUILD_OFFLINE=1 uv build --no-build-isolation --offline && \
    uv pip install --offline --no-deps dist/*.whl

FROM base AS check
WORKDIR /kora
COPY --from=build /kora/.venv /kora/.venv
COPY pyproject.toml ./
COPY knowledge/specs/artifacts/ knowledge/specs/artifacts/
COPY scripts/ci/mutation_process.py scripts/ci/mutation_models.py scripts/ci/
COPY tests/ tests/
COPY examples/feedback/ examples/feedback/
RUN install -d -m 0700 -o 10001 -g 10001 /staging
USER 10001:10001
ENV PATH="/kora/.venv/bin:${PATH}" HOME=/tmp
ENTRYPOINT ["python", "-I", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--tb=short"]
