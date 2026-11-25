# Build from the repo root:  docker build --platform linux/arm64 -f examples/memory-cs-agent/Dockerfile .
# (or scripts/build-images.sh in China-region CodeBuild). AgentCore Runtime requires ARM64.
ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
# checkov:skip=CKV_DOCKER_7: the base image is a build argument; its default is the versioned tag 3.12-slim
# nosemgrep
FROM ${BASE_IMAGE}
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
WORKDIR /app
COPY examples/memory-cs-agent/requirements.lock .
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} -r requirements.lock
# China regions only: route Memory calls to the self-hosted service (active when AGENTCORE_CN_MEMORY_ENDPOINT is set)
COPY sdk /tmp/agentcore-cn
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} /tmp/agentcore-cn && rm -rf /tmp/agentcore-cn
COPY examples/memory-cs-agent/ .
# Run as an unprivileged user (port 8080 needs no root)
RUN useradd --uid 10001 --no-create-home agent
USER 10001
EXPOSE 8080
# AgentCore Runtime checks /ping itself; this HEALTHCHECK is for local docker runs.
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/ping')"]
CMD ["opentelemetry-instrument", "python", "main.py"]
