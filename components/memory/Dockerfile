# Base image: point BASE_IMAGE at the copy mirrored into China-region ECR, e.g.
#   <account>.dkr.ecr.cn-north-1.amazonaws.com.cn/mirror/python:3.12-slim
ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
FROM ${BASE_IMAGE}

ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    MEM0_TELEMETRY=False \
    MEM0_DIR=/tmp/.mem0 \
    PORT=8080

WORKDIR /app
COPY pyproject.toml requirements.lock ./
COPY agentcore_cn_memory ./agentcore_cn_memory
# Pinned, fully resolved dependency set first; then the service itself without re-resolving.
RUN pip install -r requirements.lock && pip install --no-deps . && useradd --uid 10001 --no-create-home app
USER 10001

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/ping')"
ENTRYPOINT ["agentcore-cn-memory"]
CMD ["api"]
