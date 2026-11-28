# Base image: point BASE_IMAGE at the copy mirrored into China-region ECR, e.g.
#   <account>.dkr.ecr.cn-north-1.amazonaws.com.cn/mirror/python:3.12-slim
# Pinned by digest for reproducible builds. Rebuild on a patched base regularly: look up the current digest
# (docker buildx imagetools inspect public.ecr.aws/docker/library/python:3.12-slim) and pass it as BASE_IMAGE.
ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
# checkov:skip=CKV_DOCKER_7: the base image is a build argument; its default is pinned by digest
# nosemgrep
FROM ${BASE_IMAGE}

# PIP_INDEX_URL defaults to a third-party PyPI mirror reachable from the China Regions; replace it with a mirror you
# trust (infra: -c pipIndexUrl=...). Package hashes are verified, so the mirror cannot alter the pinned files.
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    MEM0_TELEMETRY=False \
    MEM0_DIR=/tmp/.mem0 \
    HOST=0.0.0.0 \
    PORT=8080

WORKDIR /app
COPY pyproject.toml requirements.lock ./
COPY agentcore_cn_memory ./agentcore_cn_memory
COPY certs ./certs
# Pinned, fully resolved dependency set first; then the service itself without re-resolving.
RUN pip install --require-hashes -r requirements.lock && pip install --no-deps . && useradd --uid 10001 --no-create-home app
USER 10001

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/ping')"]
ENTRYPOINT ["agentcore-cn-memory"]
CMD ["api"]
