# Build from the repo root:  docker build --platform linux/arm64 -f examples/memory-cs-agent/Dockerfile .
# (or scripts/build-images.sh in China-region CodeBuild). AgentCore Runtime requires ARM64.
ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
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
CMD ["opentelemetry-instrument", "python", "main.py"]
