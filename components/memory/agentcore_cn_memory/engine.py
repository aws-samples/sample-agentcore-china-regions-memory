"""Long-term memory records, stored and searched entirely through mem0 (pgvector backend).

Mapping between AgentCore memory records and mem0 memories:

* ``memoryRecordId``  = ``mem-`` + mem0 memory id
* mem0 ``user_id``    = AgentCore ``memoryId`` (one logical scope per memory resource)
* mem0 ``agent_id``   = the record's first namespace, so mem0's consolidation (dedup of extracted facts) happens
  within a namespace, like AgentCore
* mem0 metadata keys:
  ``acn_strategy`` (memoryStrategyId), ``acn_namespaces`` (list), ``acn_ns`` (anchored namespaces, see below),
  ``acn_ts`` (record timestamp, epoch seconds), ``acn_expires`` (epoch seconds) and ``m.<key>`` for user metadata.

Namespace prefix matching: mem0's filter language has no "starts with" operator, only ``contains``
(SQL ``LIKE '%x%'`` on pgvector). We store every namespace as ``^<namespace>$`` in ``acn_ns``; because ``^`` only
ever appears at the start of a namespace, ``contains "^<prefix>"`` is an exact prefix match.
"""

from __future__ import annotations

import logging
import os
import tempfile
from datetime import date, timedelta
from typing import Any

from .config import Settings
from .errors import ResourceNotFoundException, ValidationException
from .serde import now, to_epoch

os.environ.setdefault("MEM0_TELEMETRY", "False")  # no outbound telemetry from China regions

log = logging.getLogger(__name__)

META_PREFIX = "m."
RECORD_PREFIX = "mem-"  # native memoryRecordId pattern is mem-[a-zA-Z0-9-_]* (40-50 chars); mem0 ids are UUIDs


def _record_id(mem0_id: str) -> str:
    return RECORD_PREFIX + str(mem0_id)


def _mem0_id(record_id: str) -> str:
    return record_id[len(RECORD_PREFIX):] if record_id.startswith(RECORD_PREFIX) else record_id


def mem0_config(settings: Settings) -> dict[str, Any]:
    llm = {"provider": "openai", "config": {"model": settings.llm_model, "api_key": settings.llm_api_key or "unused",
                                            "openai_base_url": settings.llm_base_url}}
    embedder = {
        "provider": "openai",
        "config": {
            "model": settings.embedding_model,
            "api_key": settings.embedding_api_key or "unused",
            "openai_base_url": settings.embedding_base_url,
            "embedding_dims": settings.embedding_dims,
        },
    }
    return {
        "llm": llm,
        "embedder": embedder,
        "vector_store": {
            "provider": "pgvector",
            "config": {
                "connection_string": settings.database_url,
                "collection_name": settings.mem0_collection,
                "embedding_model_dims": settings.embedding_dims,
                "hnsw": True,
            },
        },
        "history_db_path": os.environ.get("MEM0_HISTORY_DB", os.path.join(tempfile.gettempdir(), "mem0_history.db")),
    }


def build_mem0(settings: Settings):
    from mem0 import Memory

    memory = Memory.from_config(mem0_config(settings))
    _ensure_collection(memory, settings)
    return memory


# Any constant shared by all replicas; serialises creation of mem0's pgvector table.
_COLLECTION_LOCK = 0x61636E6D  # "acnm"


def _ensure_collection(memory, settings: Settings) -> None:
    """Create mem0's pgvector table at startup, one replica at a time.

    mem0 2.2.1 creates the table lazily on the first add/search. With several api replicas the first concurrent
    requests of a fresh deployment raced on CREATE TABLE (DuplicateTable / UniqueViolation on pg_type -> HTTP 500).
    """
    store = getattr(memory, "vector_store", None)
    ensure = getattr(store, "_ensure_collection", None)  # private in mem0 2.2.1 (version is pinned)
    if ensure is None:
        return
    import psycopg

    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_COLLECTION_LOCK,))
        try:
            ensure()
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_COLLECTION_LOCK,))


# ---------------------------------------------------------------- metadata (AgentCore <-> mem0)


def _encode_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (metadata or {}).items():
        if "stringValue" in value:
            out[META_PREFIX + key] = value["stringValue"]
        elif "numberValue" in value:
            out[META_PREFIX + key] = float(value["numberValue"])
        elif "dateTimeValue" in value:
            out[META_PREFIX + key] = to_epoch(value["dateTimeValue"])
            out[META_PREFIX + key + "#dt"] = True
        elif "stringListValue" in value:
            out[META_PREFIX + key] = list(value["stringListValue"])
    return out


def _decode_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if not key.startswith(META_PREFIX) or key.endswith("#dt"):
            continue
        name = key[len(META_PREFIX):]
        if payload.get(key + "#dt"):
            out[name] = {"dateTimeValue": value}
        elif isinstance(value, list):
            out[name] = {"stringListValue": value}
        elif isinstance(value, (int, float)):
            out[name] = {"numberValue": value}
        else:
            out[name] = {"stringValue": str(value)}
    return out


_FILTER_OPS = {
    "EQUALS_TO": None,
    "GREATER_THAN": "gt",
    "GREATER_THAN_OR_EQUALS": "gte",
    "LESS_THAN": "lt",
    "LESS_THAN_OR_EQUALS": "lte",
    "BEFORE": "lt",
    "AFTER": "gt",
    "CONTAINS": "contains",
}


def _metadata_filters(filters: list[dict[str, Any]] | None) -> tuple[dict[str, Any], list[dict[str, Any]], list]:
    """Translate AgentCore metadataFilters into mem0 filters.

    Returns (mem0 filters ANDed together, conditions to negate, python post-filters). Filters are written in the
    vector-store dialect (``$not`` etc.) because ``Memory.get_all`` passes them to pgvector unprocessed.
    """
    out: dict[str, Any] = {}
    negations: list[dict[str, Any]] = []
    post: list = []
    for f in filters or []:
        key = META_PREFIX + f["left"]["metadataKey"]
        op = f["operator"]
        right = (f.get("right") or {}).get("metadataValue") or {}
        if op == "EXISTS":
            out.setdefault(key, "*")  # any other condition on the key already implies it exists
            continue
        if op == "NOT_EXISTS":
            negations.append({key: "*"})
            continue
        if op not in _FILTER_OPS:
            raise ValidationException(f"Unsupported metadata filter operator: {op}")
        if "dateTimeValue" in right:
            value: Any = to_epoch(right["dateTimeValue"])
        elif "numberValue" in right:
            value = right["numberValue"]
        elif "stringListValue" in right:
            value = list(right["stringListValue"])
        else:
            value = right.get("stringValue")
        mem0_op = _FILTER_OPS[op]
        if mem0_op is None:
            mem0_op = "in" if isinstance(value, list) else "eq"
        elif mem0_op == "contains":
            values = value if isinstance(value, list) else [value]
            if len(values) > 1:  # mem0 takes one value per operator; check the rest in Python
                post.append(lambda payload, k=key, vs=values[1:]: all(v in (payload.get(k) or []) for v in vs))
            value = values[0]
        # Conditions are ANDed: several operators on one key are combined in the same mem0 condition; a repeated
        # operator on the same key is checked in Python instead of overwriting the first one.
        current = out.get(key)
        if not isinstance(current, dict):
            out[key] = {mem0_op: value}
        elif mem0_op not in current:
            current[mem0_op] = value
        else:
            post.append(lambda payload, k=key, o=mem0_op, v=value: _matches(payload.get(k), o, v))
    return out, negations, post


def _matches(actual: Any, op: str, expected: Any) -> bool:
    """Python check of one translated condition (used when a key carries the same operator twice)."""
    if actual is None:
        return False
    if op == "eq":
        return actual == expected
    if op == "in":
        return actual in expected
    if op == "contains":
        return expected in actual if isinstance(actual, (list, str)) else False
    try:
        a, b = float(actual), float(expected)
    except (TypeError, ValueError):
        return False
    return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]


def _anchor(namespaces: list[str]) -> str:
    return "".join(f"^{ns}$" for ns in namespaces)


def scope_filters(memory_id: str, namespace: str | None, namespace_path: str | None, strategy_id: str | None,
                  exact: bool = False) -> dict[str, Any]:
    filters: dict[str, Any] = {"user_id": memory_id}
    if namespace:
        filters["acn_ns"] = {"contains": f"^{namespace}$" if exact else "^" + namespace}
    elif namespace_path:
        path = namespace_path.rstrip("/")
        filters["$or"] = [{"acn_ns": {"contains": f"^{path}$"}}, {"acn_ns": {"contains": f"^{path}/"}}]
    else:
        raise ValidationException("Either namespace or namespacePath is required")
    if strategy_id:
        filters["acn_strategy"] = {"eq": strategy_id}
    return filters


def to_record(memory_id: str, item: dict[str, Any], with_score: bool = False) -> dict[str, Any]:
    meta = item.get("metadata") or {}
    record: dict[str, Any] = {
        "memoryRecordId": _record_id(item["id"]),
        "content": {"text": item.get("memory", "")},
        "memoryStrategyId": meta.get("acn_strategy", ""),
        "namespaces": meta.get("acn_namespaces") or [item.get("agent_id", "")],
        "createdAt": to_epoch(item.get("created_at")) or to_epoch(now()),
        "timestamp": meta.get("acn_ts") or to_epoch(item.get("created_at")),
    }
    user_meta = _decode_metadata(meta)
    if user_meta:
        record["metadata"] = user_meta
    if meta.get("acn_expires"):
        record["expiresAt"] = meta["acn_expires"]
    if with_score and item.get("score") is not None:
        record["score"] = float(item["score"])
    return record


class RecordStore:
    """AgentCore memory-record operations on top of a mem0 ``Memory`` instance."""

    def __init__(self, memory, settings: Settings):
        self.mem0 = memory
        self.settings = settings

    # ------------------------------------------------------------ writes

    def _metadata(self, namespaces: list[str], strategy_id: str | None, timestamp: float | None,
                  metadata: dict[str, Any] | None, expiry_days: int | None) -> tuple[dict[str, Any], str | None]:
        meta = {
            "acn_strategy": strategy_id or "",
            "acn_namespaces": list(namespaces),
            "acn_ns": _anchor(namespaces),
            "acn_ts": timestamp or to_epoch(now()),
            **_encode_metadata(metadata),
        }
        expiration = None
        if expiry_days:
            expiration = (date.today() + timedelta(days=int(expiry_days))).isoformat()
            meta["acn_expires"] = to_epoch(now() + timedelta(days=int(expiry_days)))
        return meta, expiration

    def add_raw(self, memory_id: str, text: str, namespaces: list[str], strategy_id: str | None = None,
                timestamp: float | None = None, metadata: dict[str, Any] | None = None,
                expiry_days: int | None = None) -> str:
        """Store ``text`` verbatim (no LLM inference). Returns the new memoryRecordId."""
        if not namespaces:
            raise ValidationException("namespaces must not be empty")
        meta, expiration = self._metadata(namespaces, strategy_id, timestamp, metadata, expiry_days)
        result = self.mem0.add(
            [{"role": "user", "content": text}],
            user_id=memory_id,
            agent_id=namespaces[0],
            metadata=meta,
            infer=False,
            expiration_date=expiration,
        )
        return _record_id(result["results"][0]["id"])

    def extract(self, memory_id: str, messages: list[dict[str, str]], namespace: str, strategy_id: str,
                instructions: str, expiry_days: int | None = None) -> list[str]:
        """Let mem0 extract and consolidate facts from ``messages`` into ``namespace``."""
        meta, expiration = self._metadata([namespace], strategy_id, None, None, expiry_days)
        result = self.mem0.add(
            messages,
            user_id=memory_id,
            agent_id=namespace,
            metadata=meta,
            infer=True,
            prompt=instructions,
            expiration_date=expiration,
        )
        return [_record_id(r["id"]) for r in result.get("results", []) if r.get("event") in ("ADD", "UPDATE")]

    def update(self, memory_id: str, record_id: str, text: str | None, namespaces: list[str] | None,
               strategy_id: str | None, timestamp: float | None, metadata: dict[str, Any] | None) -> None:
        self.get(memory_id, record_id)
        meta: dict[str, Any] = {}
        if namespaces:
            meta.update({"acn_namespaces": list(namespaces), "acn_ns": _anchor(namespaces)})
        if strategy_id is not None:
            meta["acn_strategy"] = strategy_id
        if timestamp:
            meta["acn_ts"] = timestamp
        meta.update(_encode_metadata(metadata))
        self.mem0.update(_mem0_id(record_id), text=text, metadata=meta or None)

    def delete(self, memory_id: str, record_id: str) -> None:
        self.get(memory_id, record_id)
        self.mem0.delete(_mem0_id(record_id))

    def delete_all(self, memory_id: str) -> None:
        try:
            self.mem0.delete_all(user_id=memory_id)
        except Exception:  # empty scope / missing collection, or a real failure: records may remain
            log.warning("deleting long-term records of %s failed; some records may remain", memory_id, exc_info=True)

    # ------------------------------------------------------------ reads

    def get(self, memory_id: str, record_id: str) -> dict[str, Any]:
        try:
            item = self.mem0.get(_mem0_id(record_id))
        except Exception:
            item = None
        if not item or item.get("user_id") != memory_id:
            raise ResourceNotFoundException(f"Memory record {record_id} not found")
        return to_record(memory_id, item)

    def search(self, memory_id: str, query: str, top_k: int, namespace: str | None, namespace_path: str | None,
               strategy_id: str | None, metadata_filters: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        filters, post = self._filters(memory_id, namespace, namespace_path, strategy_id, metadata_filters)
        fetch = top_k * 4 if post else top_k
        result = self.mem0.search(query, top_k=fetch, filters=filters, threshold=self.settings.search_threshold)
        items = [i for i in result.get("results", []) if all(p(i.get("metadata") or {}) for p in post)]
        return [to_record(memory_id, item, with_score=True) for item in items[:top_k]]

    def list(self, memory_id: str, limit: int, namespace: str | None, namespace_path: str | None,
             strategy_id: str | None, metadata_filters: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        filters, post = self._filters(memory_id, namespace, namespace_path, strategy_id, metadata_filters)
        # mem0's pgvector get_all is `SELECT ... LIMIT n` without ORDER BY, so asking it for `limit` rows returns an
        # arbitrary subset. Scan the whole scope (bounded by list_scan_limit), sort newest first, then slice.
        scan = max(limit, self.settings.list_scan_limit)
        result = self.mem0.get_all(filters=filters, top_k=scan)
        rows = result.get("results", [])
        if len(rows) >= scan:
            log.warning("list scan hit MEMORY_LIST_SCAN_LIMIT=%d for %s; ordering beyond it is not guaranteed", scan, memory_id)
        items = [i for i in rows if all(p(i.get("metadata") or {}) for p in post)]
        records = [to_record(memory_id, item) for item in items]
        records.sort(key=lambda r: (r["createdAt"], r["memoryRecordId"]), reverse=True)
        return records[:limit]

    def _filters(self, memory_id, namespace, namespace_path, strategy_id, metadata_filters):
        filters = scope_filters(memory_id, namespace, namespace_path, strategy_id, self.settings.namespace_match == "exact")
        extra, negations, post = _metadata_filters(metadata_filters)
        filters.update(extra)
        if negations:
            filters["$not"] = negations
        return filters, post
