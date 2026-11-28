# Build from the repo root:  docker build --platform linux/arm64 -f examples/memory-cs-agent/Dockerfile .
# (or scripts/build-images.sh in China-region CodeBuild). AgentCore Runtime requires ARM64.
# Pinned by digest for reproducible builds. Rebuild on a patched base regularly: look up the current digest
# (docker buildx imagetools inspect public.ecr.aws/docker/library/python:3.12-slim) and pass it as BASE_IMAGE.
ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
# checkov:skip=CKV_DOCKER_7: the base image is a build argument; its default is pinned by digest
# nosemgrep
FROM ${BASE_IMAGE}
# PIP_INDEX_URL defaults to a third-party PyPI mirror reachable from the China Regions; replace it with a mirror you
# trust (infra: -c pipIndexUrl=...). Package hashes are verified, so the mirror cannot alter the pinned files.
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
WORKDIR /app
COPY examples/memory-cs-agent/requirements.lock .
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} --require-hashes -r requirements.lock
# China regions only: route Memory calls to the self-hosted service (active when AGENTCORE_CN_MEMORY_ENDPOINT is set)
COPY sdk /tmp/agentcore-cn
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} --no-deps /tmp/agentcore-cn && rm -rf /tmp/agentcore-cn
COPY examples/memory-cs-agent/ .
# Run as an unprivileged user (port 8080 needs no root)
RUN useradd --uid 10001 --no-create-home agent
USER 10001
EXPOSE 8080
# AgentCore Runtime checks /ping itself; this HEALTHCHECK is for local docker runs.
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/ping')"]
CMD ["opentelemetry-instrument", "python", "main.py"]
