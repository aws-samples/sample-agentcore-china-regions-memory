"""HTTP routes mirroring the restJson1 bindings of ``bedrock-agentcore`` / ``bedrock-agentcore-control`` Memory APIs."""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .errors import ApiError, ValidationException, api_error_handler, error_response
from .serde import memory_id_of
from .service import MemoryService

log = logging.getLogger(__name__)
audit_log = logging.getLogger("agentcore_cn_memory.audit")


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ValidationException("Request body is not valid JSON") from exc


# (method, path, MemoryService method, success status). POST / PUT handlers also pass the JSON body; path parameters
# are passed in path order, the first one being the memory id.
ROUTES: tuple[tuple[str, str, str, int], ...] = (
    # control plane (bedrock-agentcore-control)
    ("POST", "/memories/create", "create_memory", 202),
    ("POST", "/memories/", "list_memories", 200),
    ("GET", "/memories/{memory_id}/details", "get_memory", 200),
    ("PUT", "/memories/{memory_id}/update", "update_memory", 202),
    ("DELETE", "/memories/{memory_id}/delete", "delete_memory", 202),
    # events (bedrock-agentcore)
    ("POST", "/memories/{memory_id}/events", "create_event", 201),
    ("POST", "/memories/{memory_id}/ingest", "ingest_data", 202),
    ("POST", "/memories/{memory_id}/actors", "list_actors", 200),
    ("POST", "/memories/{memory_id}/actor/{actor_id}/sessions", "list_sessions", 200),
    ("POST", "/memories/{memory_id}/actor/{actor_id}/sessions/{session_id}", "list_events", 200),
    ("GET", "/memories/{memory_id}/actor/{actor_id}/sessions/{session_id}/events/{event_id}", "get_event", 200),
    ("DELETE", "/memories/{memory_id}/actor/{actor_id}/sessions/{session_id}/events/{event_id}", "delete_event", 200),
    # memory records (bedrock-agentcore)
    ("POST", "/memories/{memory_id}/retrieve", "retrieve_records", 200),
    ("POST", "/memories/{memory_id}/memoryRecords", "list_records", 200),
    ("POST", "/memories/{memory_id}/memoryRecords/batchCreate", "batch_create_records", 201),
    ("POST", "/memories/{memory_id}/memoryRecords/batchUpdate", "batch_update_records", 200),
    ("POST", "/memories/{memory_id}/memoryRecords/batchDelete", "batch_delete_records", 200),
    ("GET", "/memories/{memory_id}/memoryRecord/{record_id}", "get_record", 200),
    ("DELETE", "/memories/{memory_id}/memoryRecords/{record_id}", "delete_record", 200),
    # extraction jobs (bedrock-agentcore)
    ("POST", "/memories/{memory_id}/extractionJobs", "list_extraction_jobs", 200),
    ("POST", "/memories/{memory_id}/extractionJobs/start", "start_extraction_job", 200),
)


async def _ping() -> dict[str, str]:
    return {"status": "Healthy"}


async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error", exc_info=exc)
    return error_response("ServiceException", 500, "Internal service error")


# Set by API Gateway from $context.identity.userArn after it has verified the caller's SigV4 signature and IAM policy.
# Only API Gateway can reach the service (security groups), so the value is trusted for audit logging only.
CALLER_HEADER = "X-AgentCore-CN-Caller"


async def _audit_middleware(request: Request, call_next):
    if request.url.path == "/ping":
        return await call_next(request)
    response = await call_next(request)
    _audit(request, request.headers.get(CALLER_HEADER), response.status_code)
    return response


def _audit(request: Request, caller: str | None, status: int) -> None:
    """One audit line per API call: caller ARN, operation, memory id, status. Never headers or payloads."""
    route = request.scope.get("route")
    memory = request.scope.get("path_params", {}).get("memory_id")
    audit_log.info("audit caller=%s operation=%s memory=%s status=%s", caller or "-",
                   getattr(route, "name", None) or request.method, memory_id_of(unquote(memory)) if memory else "-", status)


class _Operation:
    """Endpoint for one route: path parameters (in path order) + JSON body for POST/PUT -> MemoryService method."""

    def __init__(self, method: str, path: str, operation: str, status: int):
        self.params = re.findall(r"{(\w+)}", path)
        self.with_body = method in ("POST", "PUT")
        self.operation, self.status = operation, status

    async def __call__(self, request: Request) -> JSONResponse:
        # Path parameters arrive with "/" still escaped (see _KeepEncodedSlashes); the first one is always the
        # memory id, which data-plane callers may pass as a full ARN.
        args: list[Any] = [unquote(request.path_params[name]) for name in self.params]
        if args:
            args[0] = memory_id_of(args[0])
        if self.with_body:
            args.append(await _body(request))
        fn = getattr(request.app.state.service, self.operation)
        return JSONResponse(await run_in_threadpool(fn, *args), status_code=self.status)


def create_app(service: MemoryService) -> FastAPI:
    # redirect_slashes off: a 307 would break botocore and expose the internal host name in Location.
    app = FastAPI(title="AgentCore Memory (China regions)", docs_url=None, redoc_url=None, redirect_slashes=False)
    app.state.service = service
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(Exception, _unexpected)
    app.add_middleware(BaseHTTPMiddleware, dispatch=_audit_middleware)
    app.add_api_route("/ping", _ping, methods=["GET"])
    for method, path, operation, status in ROUTES:
        app.add_api_route(path, _Operation(method, path, operation, status), methods=[method], name=operation)
        if path.endswith("/"):  # API Gateway's {proxy+} drops the trailing slash (ListMemories: POST /memories/)
            app.add_api_route(path.rstrip("/"), _Operation(method, path, operation, status), methods=[method], name=operation)
    return _KeepEncodedSlashes(app)


class _KeepEncodedSlashes:
    """ASGI wrapper: keep ``%2F`` inside path segments so ids containing "/" (actorId, memory ARNs) route correctly.

    Starlette routes on the percent-decoded path, so an encoded slash would split a path parameter in two.
    We re-derive ``path`` from ``raw_path`` with slashes double-escaped; ``call`` unquotes parameters again.
    """

    def __init__(self, app):
        self.app = app

    def __getattr__(self, name):
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("raw_path"):
            raw = scope["raw_path"].decode("latin-1")
            scope = dict(scope, path=unquote(raw.replace("%2F", "%252F").replace("%2f", "%252F")))
        await self.app(scope, receive, send)
