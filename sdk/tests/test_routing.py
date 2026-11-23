import base64
import json
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.awsrequest import AWSResponse

import agentcore_cn


class _Raw:
    def __init__(self, body: bytes):
        self._body = body

    def stream(self, **_):
        yield self._body


@pytest.fixture
def captured(monkeypatch):
    """Capture outgoing requests and answer them locally instead of hitting the network."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    agentcore_cn.install()
    seen = []

    def responder(request, **_):
        seen.append(request)
        return AWSResponse(request.url, 200, {}, _Raw(b"{}"))

    def make(service):
        client = boto3.Session(region_name="cn-north-1").client(service)
        client.meta.events.register("before-send", responder)
        return client

    return make, seen


def test_memory_data_plane_is_rerouted(captured, monkeypatch):
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", "http://memory.internal:8080/base")
    make, seen = captured
    make("bedrock-agentcore").list_events(memoryId="memory-0000001", actorId="a", sessionId="s", maxResults=5)
    url = urlsplit(seen[-1].url)
    assert (url.scheme, url.netloc, url.path) == ("http", "memory.internal:8080", "/base/memories/memory-0000001/actor/a/sessions/s")

    identity = json.loads(base64.b64decode(seen[-1].headers[agentcore_cn.IDENTITY_HEADER]))
    sts = urlsplit(identity["url"])
    assert sts.netloc == "sts.cn-north-1.amazonaws.com.cn"
    query = parse_qs(sts.query)
    assert query["Action"] == ["GetCallerIdentity"] and "X-Amz-Signature" in query


def test_memory_control_plane_is_rerouted(captured, monkeypatch):
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", "http://memory.internal:8080")
    make, seen = captured
    make("bedrock-agentcore-control").get_memory(memoryId="memory-0000001")
    assert seen[-1].url == "http://memory.internal:8080/memories/memory-0000001/details"


def test_query_string_is_kept(captured, monkeypatch):
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", "http://memory.internal:8080")
    make, seen = captured
    make("bedrock-agentcore").get_memory_record(memoryId="memory-0000001", memoryRecordId="mem-00000000-0000-0000-0000-000000000001", namespace="/a/")
    assert seen[-1].url.startswith("http://memory.internal:8080/memories/memory-0000001/memoryRecord/mem-00000000-0000-0000-0000-000000000001?namespace=")


def test_non_memory_operations_stay_native(captured, monkeypatch):
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", "http://memory.internal:8080")
    make, seen = captured
    make("bedrock-agentcore").get_resource_oauth2_token(
        workloadIdentityToken="t", resourceCredentialProviderName="p", scopes=[], oauth2Flow="M2M"
    )
    assert urlsplit(seen[-1].url).netloc == "bedrock-agentcore.cn-north-1.amazonaws.com.cn"
    assert agentcore_cn.IDENTITY_HEADER not in seen[-1].headers

    make("bedrock-agentcore-control").list_gateways()
    assert urlsplit(seen[-1].url).netloc == "bedrock-agentcore-control.cn-north-1.amazonaws.com.cn"


def test_disabled_without_endpoint(captured, monkeypatch):
    monkeypatch.delenv("AGENTCORE_CN_MEMORY_ENDPOINT", raising=False)
    make, seen = captured
    make("bedrock-agentcore").list_actors(memoryId="memory-0000001")
    assert urlsplit(seen[-1].url).netloc == "bedrock-agentcore.cn-north-1.amazonaws.com.cn"


def test_global_region_uses_global_sts(captured, monkeypatch):
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", "http://memory.internal:8080")
    make, _ = captured
    seen = []
    client = boto3.Session(region_name="us-west-2").client("bedrock-agentcore")
    client.meta.events.register("before-send", lambda request, **_: seen.append(request) or AWSResponse(request.url, 200, {}, _Raw(b"{}")))
    client.list_actors(memoryId="memory-0000001")
    identity = json.loads(base64.b64decode(seen[-1].headers[agentcore_cn.IDENTITY_HEADER]))
    assert urlsplit(identity["url"]).netloc == "sts.us-west-2.amazonaws.com"


def test_ingest_data_is_rerouted(captured, monkeypatch):
    monkeypatch.setenv("AGENTCORE_CN_MEMORY_ENDPOINT", "http://memory.internal:8080")
    make, seen = captured
    from datetime import datetime, timezone

    make("bedrock-agentcore").ingest_data(memoryId="memory-0000001", actorId="a", contentTimestamp=datetime.now(timezone.utc),
                                          source={"inline": {"payload": [{"conversational": {"role": "USER", "content": {"text": "x"}}}]}})
    assert seen[-1].url == "http://memory.internal:8080/memories/memory-0000001/ingest"
    assert agentcore_cn.IDENTITY_HEADER in seen[-1].headers
