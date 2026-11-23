"""HTTP routes mirroring the restJson1 bindings of ``bedrock-agentcore`` / ``bedrock-agentcore-control`` Memory APIs."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .auth import IDENTITY_HEADER, Authenticator
from .errors import ApiError, ValidationException, api_error_handler, error_response
from .serde import memory_id_of
from .service import MemoryService

log = logging.getLogger(__name__)


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ValidationException("Request body is not valid JSON") from exc


def create_app(service: MemoryService, authenticator: Authenticator) -> FastAPI:
    app = FastAPI(title="AgentCore Memory (China regions)", docs_url=None, redoc_url=None)
    app.add_exception_handler(ApiError, api_error_handler)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception):
        log.exception("unhandled error")
        return error_response("ServiceException", 500, "Internal service error")

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if request.url.path != "/ping":
            try:
                request.state.caller = await run_in_threadpool(authenticator.authenticate, request.headers.get(IDENTITY_HEADER))
            except ApiError as exc:
                return error_response(exc.code, exc.status, exc.message)
        return await call_next(request)

    def call(fn, *args, status: int = 200):
        # Path parameters arrive with "/" still escaped (see _KeepEncodedSlashes); the first one is always the
        # memory id, which data-plane callers may pass as a full ARN.
        args = [unquote(a) if isinstance(a, str) else a for a in args]
        if args and isinstance(args[0], str):
            args[0] = memory_id_of(args[0])

        async def run():
            result = await run_in_threadpool(fn, *args)
            return JSONResponse(result, status_code=status)

        return run()

    @app.get("/ping")
    async def ping():
        return {"status": "Healthy"}

    # ---------------------------------------------------------------- control plane (bedrock-agentcore-control)

    @app.post("/memories/create")
    async def create_memory(request: Request):
        return await call(service.create_memory, await _body(request), status=202)

    @app.post("/memories/")
    async def list_memories(request: Request):
        return await call(service.list_memories, await _body(request))

    @app.get("/memories/{memory_id}/details")
    async def get_memory(memory_id: str):
        return await call(service.get_memory, memory_id)

    @app.put("/memories/{memory_id}/update")
    async def update_memory(memory_id: str, request: Request):
        return await call(service.update_memory, memory_id, await _body(request), status=202)

    @app.delete("/memories/{memory_id}/delete")
    async def delete_memory(memory_id: str):
        return await call(service.delete_memory, memory_id, status=202)

    # ---------------------------------------------------------------- events (bedrock-agentcore)

    @app.post("/memories/{memory_id}/events")
    async def create_event(memory_id: str, request: Request):
        return await call(service.create_event, memory_id, await _body(request), status=201)

    @app.post("/memories/{memory_id}/ingest")
    async def ingest_data(memory_id: str, request: Request):
        return await call(service.ingest_data, memory_id, await _body(request), status=202)

    @app.post("/memories/{memory_id}/actors")
    async def list_actors(memory_id: str, request: Request):
        return await call(service.list_actors, memory_id, await _body(request))

    @app.post("/memories/{memory_id}/actor/{actor_id}/sessions")
    async def list_sessions(memory_id: str, actor_id: str, request: Request):
        return await call(service.list_sessions, memory_id, actor_id, await _body(request))

    @app.post("/memories/{memory_id}/actor/{actor_id}/sessions/{session_id}")
    async def list_events(memory_id: str, actor_id: str, session_id: str, request: Request):
        return await call(service.list_events, memory_id, actor_id, session_id, await _body(request))

    @app.get("/memories/{memory_id}/actor/{actor_id}/sessions/{session_id}/events/{event_id}")
    async def get_event(memory_id: str, actor_id: str, session_id: str, event_id: str):
        return await call(service.get_event, memory_id, actor_id, session_id, event_id)

    @app.delete("/memories/{memory_id}/actor/{actor_id}/sessions/{session_id}/events/{event_id}")
    async def delete_event(memory_id: str, actor_id: str, session_id: str, event_id: str):
        return await call(service.delete_event, memory_id, actor_id, session_id, event_id)

    # ---------------------------------------------------------------- memory records (bedrock-agentcore)

    @app.post("/memories/{memory_id}/retrieve")
    async def retrieve(memory_id: str, request: Request):
        return await call(service.retrieve_records, memory_id, await _body(request))

    @app.post("/memories/{memory_id}/memoryRecords")
    async def list_records(memory_id: str, request: Request):
        return await call(service.list_records, memory_id, await _body(request))

    @app.post("/memories/{memory_id}/memoryRecords/batchCreate")
    async def batch_create(memory_id: str, request: Request):
        return await call(service.batch_create_records, memory_id, await _body(request), status=201)

    @app.post("/memories/{memory_id}/memoryRecords/batchUpdate")
    async def batch_update(memory_id: str, request: Request):
        return await call(service.batch_update_records, memory_id, await _body(request))

    @app.post("/memories/{memory_id}/memoryRecords/batchDelete")
    async def batch_delete(memory_id: str, request: Request):
        return await call(service.batch_delete_records, memory_id, await _body(request))

    @app.get("/memories/{memory_id}/memoryRecord/{record_id}")
    async def get_record(memory_id: str, record_id: str):
        return await call(service.get_record, memory_id, record_id)

    @app.delete("/memories/{memory_id}/memoryRecords/{record_id}")
    async def delete_record(memory_id: str, record_id: str):
        return await call(service.delete_record, memory_id, record_id)

    # ---------------------------------------------------------------- extraction jobs (bedrock-agentcore)

    @app.post("/memories/{memory_id}/extractionJobs")
    async def list_jobs(memory_id: str, request: Request):
        return await call(service.list_extraction_jobs, memory_id, await _body(request))

    @app.post("/memories/{memory_id}/extractionJobs/start")
    async def start_job(memory_id: str, request: Request):
        return await call(service.start_extraction_job, memory_id, await _body(request))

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
