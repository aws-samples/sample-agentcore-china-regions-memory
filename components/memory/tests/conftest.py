"""Test harness: embedded PostgreSQL + pgvector (pgserver), real mem0, fake LLM / embedder, API on a local port."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import tempfile
import threading
import time

import httpx
import pytest

DIMS = 64


class FakeEmbedder:
    """Deterministic bag-of-words hashing embedder, so semantic search behaves sensibly offline."""

    def embed(self, text, memory_action=None):
        vec = [0.0] * DIMS
        for token in re.findall(r"\w+", text.lower()):
            vec[int(hashlib.md5(token.encode(), usedforsecurity=False).hexdigest(), 16) % DIMS] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_batch(self, texts, memory_action=None):
        return [self.embed(t, memory_action) for t in texts]


class FakeMem0LLM:
    """Plays mem0's additive-extraction LLM: every user message becomes one fact."""

    def __init__(self):
        self.calls = []

    def generate_response(self, messages, response_format=None, **_):
        self.calls.append(messages)
        new_messages = messages[-1]["content"].split("## New Messages", 1)[1].split("## Observation Date", 1)[0]
        facts = re.findall(r"(?im)^\s*user:\s*(.+)$", new_messages)
        return json.dumps({"memory": [{"text": f.strip()} for f in facts]})


class FakeChat:
    def __init__(self):
        self.calls = []

    def complete(self, system, user):
        self.calls.append((system, user))
        if "running summary" in system:
            return "SUMMARY: " + " | ".join(re.findall(r"(?m)^user: (.+)$", user))
        if "episode" in system.lower():
            return "EPISODE: " + user.splitlines()[0]
        return "INSIGHT: reuse what worked"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def postgres_url():
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(tempfile.mkdtemp(prefix="acn-pg-"), cleanup_mode="stop")
    server.psql("CREATE DATABASE agentcore_memory;")
    uri = server.get_uri("agentcore_memory")
    yield uri
    server.cleanup()


@pytest.fixture(scope="session")
def stack(postgres_url):
    os.environ.update(
        {
            "DATABASE_URL": postgres_url,
            "AWS_REGION": "cn-north-1",
            "MEMORY_ACCOUNT_ID": "123456789012",
            "EMBEDDING_DIMS": str(DIMS),
            "LLM_BASE_URL": "http://127.0.0.1:9/v1",  # never called: tests use a fake LLM and embedder
            "LLM_MODEL": "test-chat",
            "MEMORY_ALLOWED_PRINCIPALS": "arn:aws-cn:sts::123456789012:assumed-role/AgentRuntimeRole/*",
            "EMBEDDING_MODEL": "test-embedding",
            "EXTRACTION_DELAY_SECONDS": "0",
            "MEM0_HISTORY_DB": os.path.join(tempfile.mkdtemp(), "history.db"),
        }
    )
    import uvicorn

    from agentcore_cn_memory.app import create_app
    from agentcore_cn_memory.auth import Authenticator
    from agentcore_cn_memory.config import Settings
    from agentcore_cn_memory.db import Database
    from agentcore_cn_memory.engine import RecordStore, build_mem0
    from agentcore_cn_memory.service import MemoryService
    from agentcore_cn_memory.worker import ExtractionWorker

    settings = Settings()
    db = Database(settings.database_url)
    db.migrate()
    mem0 = build_mem0(settings)
    mem0.llm = FakeMem0LLM()
    mem0.embedding_model = FakeEmbedder()
    records = RecordStore(mem0, settings)
    chat = FakeChat()

    class RecordingAuthenticator(Authenticator):
        """Checks the SDK attached a presigned STS URL, without calling STS."""

        seen: list[str] = []

        def _call_sts(self, header):
            import base64

            url = json.loads(base64.b64decode(header))["url"]
            assert "Action=GetCallerIdentity" in url and "X-Amz-Signature=" in url
            self.seen.append(url)
            return "arn:aws-cn:sts::123456789012:assumed-role/AgentRuntimeRole/session"

    auth = RecordingAuthenticator(settings)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(MemoryService(db, records, settings), auth), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(endpoint + "/ping").status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)

    worker = ExtractionWorker(db, records, chat, settings)
    yield {"endpoint": endpoint, "worker": worker, "chat": chat, "mem0": mem0, "auth": auth, "db": db}
    server.should_exit = True
    thread.join(timeout=5)
    db.close()


@pytest.fixture
def agentcore_env(stack, monkeypatch):
    """Customer-side environment: only the agentcore-cn endpoint variable differs from a native deployment."""
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", stack["endpoint"])
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "cn-north-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    import agentcore_cn

    agentcore_cn.install()
    return stack


def drain(worker) -> int:
    processed = 0
    while worker.run_once():
        processed += 1
    return processed
