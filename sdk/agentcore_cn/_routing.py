"""Per-operation routing of AgentCore Memory API calls to a self-hosted endpoint.

AgentCore Memory shares the ``bedrock-agentcore`` / ``bedrock-agentcore-control`` services with Runtime,
Identity, Code Interpreter, Browser and Gateway, which ARE available natively in the China regions. Overriding the
whole service endpoint (``AWS_ENDPOINT_URL_BEDROCK_AGENTCORE``) would hijack those too, so we hook botocore's
``before-sign`` event and rewrite the URL only for Memory operations.

The self-hosted service sits behind a private API Gateway REST API with ``AWS_IAM`` authorization, so the rerouted
request is SigV4-signed for ``execute-api`` with the caller's own credentials: API Gateway verifies the signature and
evaluates IAM (resource policy + identity policy). The SDK adds no credentials of its own.
"""

from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit, urlunsplit

import botocore.handlers
import botocore.session

ENDPOINT_ENV = "AGENTCORE_CN_MEMORY_ENDPOINT"
SIGNING_NAME = "execute-api"  # API Gateway verifies the SigV4 signature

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

_installed = False


def _bare_memory_id(path: str) -> str:
    """/memories/<arn-or-id>/... -> /memories/<id>/... (the id is the ARN's last path element)."""
    prefix = "/memories/"
    if not path.startswith(prefix):
        return path
    segment, sep, rest = path[len(prefix):].partition("/")
    decoded = unquote(segment)
    if decoded.startswith("arn:"):
        segment = decoded.rsplit("/", 1)[-1]
    return prefix + segment + sep + rest


def _rewrite(url: str, endpoint: str) -> str:
    target = urlsplit(endpoint)
    original = urlsplit(url)
    # Memory ids may arrive as full ARNs ("arn:...:memory/<id>"), which botocore puts in the path with an encoded
    # "/". API Gateway decodes it, so send the bare id; the service resolves both forms the same way.
    path = target.path.rstrip("/") + _bare_memory_id(original.path)
    return urlunsplit((target.scheme, target.netloc, path, original.query, original.fragment))


def _make_handler(service: str):
    operations = _ROUTES[service]

    def handler(request, operation_name=None, request_signer=None, region_name=None, **kwargs):
        endpoint = os.environ.get(ENDPOINT_ENV)
        if not endpoint or operation_name not in operations:
            return
        request.url = _rewrite(request.url, endpoint)
        # botocore reads the signing name from the request context after before-sign: sign for API Gateway.
        request.context.setdefault("signing", {})["signing_name"] = SIGNING_NAME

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
