"""Per-operation routing of AgentCore Memory API calls to a self-hosted endpoint.

AgentCore Memory shares the ``bedrock-agentcore`` / ``bedrock-agentcore-control`` services with Runtime,
Identity, Code Interpreter, Browser and Gateway, which ARE available natively in the China regions. Overriding the
whole service endpoint (``AWS_ENDPOINT_URL_BEDROCK_AGENTCORE``) would hijack those too, so we hook botocore's
``before-sign`` event and rewrite the URL only for Memory operations.

The self-hosted service cannot verify SigV4 for ``bedrock-agentcore``, so each rerouted request also carries a
presigned STS ``GetCallerIdentity`` URL signed with the same credentials. The service calls STS with it to learn the
caller's IAM identity (the pattern used by HashiCorp Vault's AWS auth method).
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import botocore.handlers
import botocore.session
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest

ENDPOINT_ENV = "AGENTCORE_CN_MEMORY_ENDPOINT"
IDENTITY_HEADER = "X-AgentCore-CN-Identity"

DATA_PLANE_OPERATIONS = frozenset(
    {
        "CreateEvent",
        "GetEvent",
        "DeleteEvent",
        "ListEvents",
        "ListSessions",
        "ListActors",
        "RetrieveMemoryRecords",
        "ListMemoryRecords",
        "GetMemoryRecord",
        "DeleteMemoryRecord",
        "BatchCreateMemoryRecords",
        "BatchUpdateMemoryRecords",
        "BatchDeleteMemoryRecords",
        "StartMemoryExtractionJob",
        "ListMemoryExtractionJobs",
        "IngestData",
    }
)
CONTROL_PLANE_OPERATIONS = frozenset({"CreateMemory", "GetMemory", "UpdateMemory", "DeleteMemory", "ListMemories"})

_ROUTES = {
    "bedrock-agentcore": DATA_PLANE_OPERATIONS,
    "bedrock-agentcore-control": CONTROL_PLANE_OPERATIONS,
}

_IDENTITY_TTL_SECONDS = 600  # presigned URL is valid for 900s; refresh well before expiry
_identity_cache: dict[tuple[str, str], tuple[float, str]] = {}
_identity_lock = threading.Lock()
_installed = False


def _sts_host(region: str) -> str:
    suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    return f"sts.{region}.{suffix}"


def _identity_header(credentials, region: str) -> str:
    """Return a cached base64 JSON document holding a presigned STS GetCallerIdentity URL."""
    frozen = credentials.get_frozen_credentials()
    key = (frozen.access_key, region)
    now = time.time()
    with _identity_lock:
        cached = _identity_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    request = AWSRequest(
        method="GET",
        url=f"https://{_sts_host(region)}/?Action=GetCallerIdentity&Version=2011-06-15",
    )
    SigV4QueryAuth(frozen, "sts", region, expires=900).add_auth(request)
    value = base64.b64encode(json.dumps({"url": request.url, "headers": {}}).encode()).decode()

    with _identity_lock:
        _identity_cache[key] = (now + _IDENTITY_TTL_SECONDS, value)
    return value


def _rewrite(url: str, endpoint: str) -> str:
    target = urlsplit(endpoint)
    original = urlsplit(url)
    path = target.path.rstrip("/") + original.path
    return urlunsplit((target.scheme, target.netloc, path, original.query, original.fragment))


def _make_handler(service: str):
    operations = _ROUTES[service]

    def handler(request, operation_name=None, request_signer=None, region_name=None, **kwargs):
        endpoint = os.environ.get(ENDPOINT_ENV)
        if not endpoint or operation_name not in operations:
            return
        request.url = _rewrite(request.url, endpoint)
        credentials = getattr(request_signer, "_credentials", None)
        if credentials is not None:
            region = region_name or getattr(request_signer, "_region_name", None) or "cn-north-1"
            request.headers[IDENTITY_HEADER] = _identity_header(credentials, region)

    handler.__name__ = f"agentcore_cn_route_{service.replace('-', '_')}"
    return handler


_HANDLERS = [(f"before-sign.{service}", _make_handler(service)) for service in _ROUTES]


def install() -> None:
    """Enable Memory routing for every botocore session (existing default session and all future ones)."""
    global _installed
    if _installed:
        return
    botocore.handlers.BUILTIN_HANDLERS.extend(_HANDLERS)
    try:
        import boto3

        if boto3.DEFAULT_SESSION is not None:
            register(boto3.DEFAULT_SESSION._session)
    except ImportError:
        pass
    _installed = True


def register(session: botocore.session.Session) -> None:
    """Register routing on a session created before :func:`install` ran."""
    for event, handler in _HANDLERS:
        session.register(event, handler, unique_id=handler.__name__)
