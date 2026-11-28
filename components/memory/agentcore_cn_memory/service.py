"""AgentCore Memory operations (control plane, events, memory records, extraction jobs)."""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from . import strategies as strat
from .config import Settings
from .db import Database
from .engine import RecordStore
from .errors import ResourceNotFoundException, ValidationException
from .serde import decode_token, encode_token, from_epoch, new_event_id, now, page_size, random_suffix, require, to_epoch

_MEMORY_NAME = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,47}$")
_PAYLOAD_TYPES = ("conversational", "blob", "json")


MAX_TOP_K = 100  # upper bound for RetrieveMemoryRecords topK / maxResults
_SELECT_MEMORY = "SELECT * FROM memories WHERE memory_id = %s"
_SELECT_MEMORY_FOR_UPDATE = "SELECT * FROM memories WHERE memory_id = %s FOR UPDATE"

class MemoryService:
    def __init__(self, db: Database, records: RecordStore, settings: Settings):
        self.db = db
        self.records = records
        self.settings = settings

    # ================================================================== control plane

    def create_memory(self, body: dict[str, Any]) -> dict[str, Any]:
        require(body, "name", "eventExpiryDuration")
        name = body["name"]
        if not _MEMORY_NAME.match(name):
            raise ValidationException("name must match [a-zA-Z][a-zA-Z0-9_]{0,47}")
        expiry = int(body["eventExpiryDuration"])
        if not 3 <= expiry <= 365:
            raise ValidationException("eventExpiryDuration must be between 3 and 365 days")
        token = body.get("clientToken")
        with self.db.tx() as cur:
            if token:
                cur.execute("SELECT * FROM memories WHERE client_token = %s", (token,))
                existing = cur.fetchone()
                if existing:
                    return {"memory": self._memory_view(existing)}
            cur.execute("SELECT 1 FROM memories WHERE name = %s", (name,))
            if cur.fetchone():
                # Native AgentCore answers a duplicate name with ValidationException; the SDK's
                # create_or_get_memory relies on that code to fall back to list_memories.
                raise ValidationException(f"Memory with name {name} already exists")
            items = [strat.normalize(member, spec) for entry in body.get("memoryStrategies") or [] for member, spec in entry.items()]
            extra = {k: body[k] for k in ("indexedKeys", "namespaceKeys", "streamDeliveryResources", "tags") if body.get(k)}
            cur.execute(
                """INSERT INTO memories (memory_id, name, description, encryption_key_arn, execution_role_arn,
                       event_expiry_days, status, strategies, extra, client_token)
                   VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s) RETURNING *""",
                (f"{name}-{random_suffix()}", name, body.get("description"), body.get("encryptionKeyArn"),
                 body.get("memoryExecutionRoleArn"), expiry, Jsonb(items), Jsonb(extra), token),
            )
            return {"memory": self._memory_view(cur.fetchone())}

    def get_memory(self, memory_id: str) -> dict[str, Any]:
        return {"memory": self._memory_view(self._load_memory(memory_id))}

    def update_memory(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.db.tx() as cur:
            row = self._load_memory(memory_id, cur, lock=True)
            items: list[dict[str, Any]] = row["strategies"]
            changes = body.get("memoryStrategies") or {}
            for entry in changes.get("addMemoryStrategies") or []:
                items.extend(strat.normalize(member, spec) for member, spec in entry.items())
            by_id = {s["strategyId"]: s for s in items}
            for spec in changes.get("modifyMemoryStrategies") or []:
                target = by_id.get(spec.get("memoryStrategyId"))
                if target is None:
                    raise ValidationException(f"Unknown memoryStrategyId {spec.get('memoryStrategyId')}")
                strat.modify(target, spec)
            removed = {d["memoryStrategyId"] for d in changes.get("deleteMemoryStrategies") or []}
            items = [s for s in items if s["strategyId"] not in removed]

            expiry = body.get("eventExpiryDuration")
            if expiry is not None and not 3 <= int(expiry) <= 365:
                raise ValidationException("eventExpiryDuration must be between 3 and 365 days")
            extra = dict(row["extra"])
            if body.get("addIndexedKeys"):
                extra["indexedKeys"] = (extra.get("indexedKeys") or []) + body["addIndexedKeys"]
            for key in ("namespaceKeys", "streamDeliveryResources"):
                if key in body:
                    extra[key] = body[key]
            cur.execute(
                """UPDATE memories SET description = COALESCE(%s, description),
                       event_expiry_days = COALESCE(%s, event_expiry_days),
                       execution_role_arn = COALESCE(%s, execution_role_arn),
                       strategies = %s, extra = %s, updated_at = now()
                   WHERE memory_id = %s RETURNING *""",
                (body.get("description"), body.get("eventExpiryDuration"), body.get("memoryExecutionRoleArn"),
                 Jsonb(items), Jsonb(extra), memory_id),
            )
            return {"memory": self._memory_view(cur.fetchone())}

    def delete_memory(self, memory_id: str) -> dict[str, Any]:
        with self.db.tx() as cur:
            self._load_memory(memory_id, cur, lock=True)
            cur.execute("DELETE FROM memories WHERE memory_id = %s", (memory_id,))
        self.records.delete_all(memory_id)
        return {"memoryId": memory_id, "status": "DELETING"}

    def list_memories(self, body: dict[str, Any]) -> dict[str, Any]:
        size = page_size(body.get("maxResults"), default=10)
        offset = decode_token(body.get("nextToken")) or 0
        with self.db.tx() as cur:
            cur.execute("SELECT * FROM memories ORDER BY created_at, memory_id OFFSET %s LIMIT %s", (offset, size + 1))
            rows = cur.fetchall()
        out = {
            "memories": [
                {"arn": self.settings.memory_arn(r["memory_id"]), "id": r["memory_id"], "status": r["status"],
                 "createdAt": to_epoch(r["created_at"]), "updatedAt": to_epoch(r["updated_at"])}
                for r in rows[:size]
            ]
        }
        if len(rows) > size:
            out["nextToken"] = encode_token(offset + size)
        return out

    def _load_memory(self, memory_id: str, cur=None, lock: bool = False) -> dict[str, Any]:
        query = _SELECT_MEMORY_FOR_UPDATE if lock else _SELECT_MEMORY
        if cur is None:
            with self.db.tx() as c:
                c.execute(query, (memory_id,))
                row = c.fetchone()
        else:
            cur.execute(query, (memory_id,))
            row = cur.fetchone()
        if row is None:
            raise ResourceNotFoundException(f"Memory {memory_id} not found")
        return row

    def _memory_view(self, row: dict[str, Any]) -> dict[str, Any]:
        view: dict[str, Any] = {
            "arn": self.settings.memory_arn(row["memory_id"]),
            "id": row["memory_id"],
            "name": row["name"],
            "eventExpiryDuration": row["event_expiry_days"],
            "status": row["status"],
            "createdAt": to_epoch(row["created_at"]),
            "updatedAt": to_epoch(row["updated_at"]),
            "strategies": row["strategies"],
        }
        for column, key in (("description", "description"), ("encryption_key_arn", "encryptionKeyArn"), ("execution_role_arn", "memoryExecutionRoleArn")):
            if row.get(column):
                view[key] = row[column]
        for key in ("indexedKeys", "namespaceKeys", "streamDeliveryResources"):
            if row["extra"].get(key):
                view[key] = row["extra"][key]
        return view

    # ================================================================== events

    def create_event(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require(body, "actorId", "eventTimestamp", "payload")
        payload = body["payload"]
        for item in payload:
            if len(item) != 1 or next(iter(item)) not in _PAYLOAD_TYPES:
                raise ValidationException("Each payload item must contain exactly one of conversational, blob, json")
        session_id = body.get("sessionId") or f"session-{uuid.uuid4().hex}"
        ts = from_epoch(body["eventTimestamp"], "eventTimestamp")
        branch = body.get("branch") or {}
        token = body.get("clientToken")
        with self.db.tx() as cur:
            memory = self._load_memory(memory_id, cur)
            if token:
                cur.execute("SELECT * FROM events WHERE memory_id = %s AND client_token = %s", (memory_id, token))
                existing = cur.fetchone()
                if existing:
                    return {"event": self._event_view(existing)}
            if branch.get("rootEventId"):
                cur.execute(
                    "SELECT 1 FROM events WHERE memory_id = %s AND actor_id = %s AND session_id = %s AND event_id = %s",
                    (memory_id, body["actorId"], session_id, branch["rootEventId"]),
                )
                if cur.fetchone() is None:
                    raise ValidationException(f"rootEventId {branch['rootEventId']} not found in this session")
            cur.execute(
                """INSERT INTO events (memory_id, event_id, actor_id, session_id, event_ts, payload, branch_name,
                       root_event_id, metadata, client_token)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                (memory_id, new_event_id(ts), body["actorId"], session_id, ts, Jsonb(payload), branch.get("name"),
                 branch.get("rootEventId"), Jsonb(body.get("metadata") or {}), token),
            )
            event = cur.fetchone()
            has_messages = any("conversational" in item for item in payload)
            if memory["strategies"] and has_messages and body.get("extractionMode") != "SKIP":
                variables = (body.get("extractionConfig") or {}).get("namespaceVariables") or {}
                self._enqueue(cur, memory_id, body["actorId"], session_id, event["event_id"], variables)
        return {"event": self._event_view(event)}

    def ingest_data(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """IngestData: hand content straight to long-term extraction.

        Matches native behaviour observed in us-east-1: no event is stored, so ListActors / ListSessions / ListEvents
        do not show it; the strategies extract records from it asynchronously. The content travels inside its own
        extraction job (not debounced with the session's events).
        """
        require(body, "actorId", "contentTimestamp", "source")
        inline = (body["source"] or {}).get("inline") or {}
        payload = inline.get("payload")
        if not isinstance(payload, list) or not payload:
            raise ValidationException("source.inline.payload must be a non-empty list (only inline content is supported)")
        for item in payload:
            if len(item) != 1 or next(iter(item)) not in ("conversational", "json"):
                raise ValidationException("Each payload item must contain exactly one of conversational, json")
        from_epoch(body["contentTimestamp"], "contentTimestamp")   # validates the type
        session_id = body.get("sessionId") or str(uuid.uuid4())
        variables = (body.get("extractionConfig") or {}).get("namespaceVariables") or {}
        token = body.get("clientToken")
        with self.db.tx() as cur:
            memory = self._load_memory(memory_id, cur)
            if token:
                cur.execute("SELECT session_id FROM extraction_jobs WHERE memory_id = %s AND client_token = %s",
                            (memory_id, token))
                existing = cur.fetchone()
                if existing:
                    return {"sessionId": existing["session_id"]}
            if memory["strategies"]:
                cur.execute(
                    """INSERT INTO extraction_jobs (job_id, memory_id, actor_id, session_id, event_ids, namespace_vars,
                           payload, client_token, not_before)
                       VALUES (%s, %s, %s, %s, '{}', %s, %s, %s, now())""",
                    (f"job-{uuid.uuid4().hex}", memory_id, body["actorId"], session_id, Jsonb(variables), Jsonb(payload), token),
                )
        return {"sessionId": session_id}

    def _enqueue(self, cur, memory_id: str, actor_id: str, session_id: str, event_id: str, variables: dict) -> None:
        """Debounce: append to the session's pending job if there is one, so a burst of events is extracted together."""
        not_before = now() + timedelta(seconds=self.settings.extraction_delay_seconds)
        cur.execute(
            """SELECT job_id FROM extraction_jobs
               WHERE memory_id = %s AND actor_id = %s AND session_id = %s AND status = 'PENDING' AND strategy_id IS NULL
                     AND payload IS NULL
               FOR UPDATE SKIP LOCKED LIMIT 1""",
            (memory_id, actor_id, session_id),
        )
        job = cur.fetchone()
        if job:
            cur.execute(
                """UPDATE extraction_jobs SET event_ids = array_append(event_ids, %s), namespace_vars = namespace_vars || %s,
                       not_before = %s, updated_at = now() WHERE job_id = %s""",
                (event_id, Jsonb(variables), not_before, job["job_id"]),
            )
        else:
            cur.execute(
                """INSERT INTO extraction_jobs (job_id, memory_id, actor_id, session_id, event_ids, namespace_vars, not_before)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (f"job-{uuid.uuid4().hex}", memory_id, actor_id, session_id, [event_id], Jsonb(variables), not_before),
            )

    def get_event(self, memory_id: str, actor_id: str, session_id: str, event_id: str) -> dict[str, Any]:
        return {"event": self._event_view(self._load_event(memory_id, actor_id, session_id, event_id))}

    def delete_event(self, memory_id: str, actor_id: str, session_id: str, event_id: str) -> dict[str, Any]:
        self._load_event(memory_id, actor_id, session_id, event_id)
        with self.db.tx() as cur:
            cur.execute("DELETE FROM events WHERE memory_id = %s AND event_id = %s", (memory_id, event_id))
        return {"eventId": event_id}

    def _load_event(self, memory_id: str, actor_id: str, session_id: str, event_id: str) -> dict[str, Any]:
        with self.db.tx() as cur:
            memory = self._load_memory(memory_id, cur)
            # Same visibility as ListEvents: expired events are gone even before housekeeping deletes them.
            cur.execute(
                """SELECT * FROM events WHERE memory_id = %s AND actor_id = %s AND session_id = %s AND event_id = %s
                       AND event_ts > now() - make_interval(days => %s)""",
                (memory_id, actor_id, session_id, event_id, memory["event_expiry_days"]),
            )
            row = cur.fetchone()
        if row is None:
            raise ResourceNotFoundException(f"Event {event_id} not found")
        return row

    def list_events(self, memory_id: str, actor_id: str, session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        size = page_size(body.get("maxResults"), default=20)
        include_payloads = body.get("includePayloads", True)
        filt = body.get("filter") or {}
        where, params = self._session_scope(memory_id, actor_id, session_id)
        meta_sql, meta_params = _event_metadata_sql(filt.get("eventMetadata"))
        where += meta_sql
        params += meta_params

        with self.db.tx() as cur:
            memory = self._load_memory(memory_id, cur)
            where.append(sql.SQL("event_ts > now() - make_interval(days => %s)"))
            params.append(memory["event_expiry_days"])
            if filt.get("branch"):
                allowed = self._branch_events(cur, memory_id, actor_id, session_id, filt["branch"])
                where.append(sql.SQL("event_id = ANY(%s)"))
                params.append(list(allowed))
            cursor = decode_token(body.get("nextToken"))
            if cursor:
                where.append(sql.SQL("(event_ts, event_id) < (%s, %s)"))
                params += [from_epoch(cursor[0], "nextToken"), cursor[1]]
            # psycopg.sql composition of fixed fragments; every request value is a bound parameter
            query = sql.Composed([sql.SQL("SELECT * FROM events WHERE "), sql.SQL(" AND ").join(where),
                                  sql.SQL(" ORDER BY event_ts DESC, event_id DESC LIMIT %s")])
            cur.execute(query, (*params, size + 1))
            rows = cur.fetchall()

        out: dict[str, Any] = {"events": [self._event_view(r, include_payloads) for r in rows[:size]]}
        if len(rows) > size:
            last = rows[size - 1]
            out["nextToken"] = encode_token([to_epoch(last["event_ts"]), last["event_id"]])
        return out

    def _branch_events(self, cur, memory_id: str, actor_id: str, session_id: str, branch: dict[str, Any]) -> set[str]:
        """Event ids visible on ``branch`` (plus the parent chain up to the fork point when requested)."""
        cur.execute(
            "SELECT event_id, event_ts, branch_name, root_event_id FROM events WHERE memory_id = %s AND actor_id = %s AND session_id = %s",
            (memory_id, actor_id, session_id),
        )
        rows = cur.fetchall()
        by_id = {r["event_id"]: r for r in rows}
        name = None if branch.get("name") in (None, "main") else branch["name"]
        allowed = {r["event_id"] for r in rows if r["branch_name"] == name}
        if not branch.get("includeParentBranches"):
            return allowed
        seen = {name}
        while name is not None:
            roots = sorted((r for r in rows if r["branch_name"] == name and r["root_event_id"]), key=lambda r: r["event_ts"])
            root = by_id.get(roots[0]["root_event_id"]) if roots else None
            if root is None:
                break
            name = root["branch_name"]
            if name in seen:
                break
            seen.add(name)
            allowed |= {r["event_id"] for r in rows if r["branch_name"] == name and (r["event_ts"], r["event_id"]) <= (root["event_ts"], root["event_id"])}
        return allowed

    def list_sessions(self, memory_id: str, actor_id: str, body: dict[str, Any]) -> dict[str, Any]:
        size = page_size(body.get("maxResults"), default=20)
        offset = decode_token(body.get("nextToken")) or 0
        with self.db.tx() as cur:
            memory = self._load_memory(memory_id, cur)
            cur.execute(
                """SELECT session_id, min(created_at) AS created_at FROM events
                   WHERE memory_id = %s AND actor_id = %s AND event_ts > now() - make_interval(days => %s)
                   GROUP BY session_id ORDER BY min(created_at) DESC, session_id OFFSET %s LIMIT %s""",
                (memory_id, actor_id, memory["event_expiry_days"], offset, size + 1),
            )
            rows = cur.fetchall()
        out: dict[str, Any] = {
            "sessionSummaries": [{"sessionId": r["session_id"], "actorId": actor_id, "createdAt": to_epoch(r["created_at"])} for r in rows[:size]]
        }
        if len(rows) > size:
            out["nextToken"] = encode_token(offset + size)
        return out

    def list_actors(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        size = page_size(body.get("maxResults"), default=20)
        offset = decode_token(body.get("nextToken")) or 0
        with self.db.tx() as cur:
            memory = self._load_memory(memory_id, cur)
            cur.execute(
                """SELECT DISTINCT actor_id FROM events WHERE memory_id = %s AND event_ts > now() - make_interval(days => %s)
                   ORDER BY actor_id OFFSET %s LIMIT %s""",
                (memory_id, memory["event_expiry_days"], offset, size + 1),
            )
            rows = cur.fetchall()
        out: dict[str, Any] = {"actorSummaries": [{"actorId": r["actor_id"]} for r in rows[:size]]}
        if len(rows) > size:
            out["nextToken"] = encode_token(offset + size)
        return out

    @staticmethod
    def _session_scope(memory_id: str, actor_id: str, session_id: str) -> tuple[list[sql.Composable], list[Any]]:
        return [sql.SQL("memory_id = %s AND actor_id = %s AND session_id = %s")], [memory_id, actor_id, session_id]

    @staticmethod
    def _event_view(row: dict[str, Any], include_payloads: bool = True) -> dict[str, Any]:
        view: dict[str, Any] = {
            "memoryId": row["memory_id"],
            "actorId": row["actor_id"],
            "sessionId": row["session_id"],
            "eventId": row["event_id"],
            "eventTimestamp": to_epoch(row["event_ts"]),
            "payload": row["payload"] if include_payloads else [],
        }
        if row["branch_name"]:
            view["branch"] = {"name": row["branch_name"], **({"rootEventId": row["root_event_id"]} if row["root_event_id"] else {})}
        if row["metadata"]:
            view["metadata"] = row["metadata"]
        return view

    # ================================================================== memory records

    def retrieve_records(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require(body, "searchCriteria")
        criteria = body["searchCriteria"]
        require(criteria, "searchQuery")
        self._load_memory(memory_id)
        raw_top_k = criteria.get("topK", body.get("maxResults"))
        top_k = 10 if raw_top_k is None else int(raw_top_k)
        if not 1 <= top_k <= MAX_TOP_K:
            raise ValidationException(f"topK must be between 1 and {MAX_TOP_K}")
        records = self.records.search(memory_id, criteria["searchQuery"], top_k, body.get("namespace"), body.get("namespacePath"),
                                      criteria.get("memoryStrategyId"), criteria.get("metadataFilters"))
        return {"memoryRecordSummaries": records}

    def list_records(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self._load_memory(memory_id)
        size = page_size(body.get("maxResults"), default=20)
        offset = decode_token(body.get("nextToken")) or 0
        records = self.records.list(memory_id, offset + size + 1, body.get("namespace"), body.get("namespacePath"),
                                    body.get("memoryStrategyId"), body.get("metadataFilters"))
        out: dict[str, Any] = {"memoryRecordSummaries": records[offset:offset + size]}
        if len(records) > offset + size:
            out["nextToken"] = encode_token(offset + size)
        return out

    def get_record(self, memory_id: str, record_id: str) -> dict[str, Any]:
        self._load_memory(memory_id)
        return {"memoryRecord": self.records.get(memory_id, record_id)}

    def delete_record(self, memory_id: str, record_id: str) -> dict[str, Any]:
        self._load_memory(memory_id)
        self.records.delete(memory_id, record_id)
        return {"memoryRecordId": record_id}

    def batch_create_records(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require(body, "records")
        self._load_memory(memory_id)
        expiry = (body.get("recordExpirySpecification") or {}).get("recordExpiryDurationDays")
        ok, failed = [], []
        for rec in body["records"]:
            try:
                require(rec, "requestIdentifier", "namespaces", "content", "timestamp")
                record_id = self.records.add_raw(
                    memory_id, rec["content"].get("text", ""), rec["namespaces"], rec.get("memoryStrategyId"),
                    to_epoch(from_epoch(rec["timestamp"], "timestamp")), rec.get("metadata"), expiry,
                )
                ok.append({"memoryRecordId": record_id, "status": "SUCCEEDED", "requestIdentifier": rec["requestIdentifier"]})
            except Exception as exc:  # report per-record failures like the native API
                failed.append(_failure("", exc, rec.get("requestIdentifier")))
        return {"successfulRecords": ok, "failedRecords": failed}

    def batch_update_records(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require(body, "records")
        self._load_memory(memory_id)
        ok, failed = [], []
        for rec in body["records"]:
            record_id = rec.get("memoryRecordId", "")
            try:
                require(rec, "memoryRecordId", "timestamp")
                self.records.update(memory_id, record_id, (rec.get("content") or {}).get("text"), rec.get("namespaces"),
                                    rec.get("memoryStrategyId"), to_epoch(from_epoch(rec["timestamp"], "timestamp")), rec.get("metadata"))
                ok.append({"memoryRecordId": record_id, "status": "SUCCEEDED"})
            except Exception as exc:
                failed.append(_failure(record_id, exc))
        return {"successfulRecords": ok, "failedRecords": failed}

    def batch_delete_records(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require(body, "records")
        self._load_memory(memory_id)
        ok, failed = [], []
        for rec in body["records"]:
            record_id = rec.get("memoryRecordId", "")
            try:
                self.records.delete(memory_id, record_id)
                ok.append({"memoryRecordId": record_id, "status": "SUCCEEDED"})
            except Exception as exc:
                failed.append(_failure(record_id, exc))
        return {"successfulRecords": ok, "failedRecords": failed}

    # ================================================================== extraction jobs

    def list_extraction_jobs(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self._load_memory(memory_id)
        size = page_size(body.get("maxResults"), default=20)
        offset = decode_token(body.get("nextToken")) or 0
        filt = body.get("filter") or {}
        where: list[sql.Composable] = [sql.SQL("memory_id = %s AND status = 'FAILED'")]
        params: list[Any] = [memory_id]
        for key, column in (("strategyId", "strategy_id"), ("sessionId", "session_id"), ("actorId", "actor_id")):
            if filt.get(key):
                where.append(sql.Identifier(column) + sql.SQL(" = %s"))
                params.append(filt[key])
        with self.db.tx() as cur:
            # psycopg.sql composition of fixed fragments and identifiers; every request value is a bound parameter
            query = sql.Composed([sql.SQL("SELECT * FROM extraction_jobs WHERE "), sql.SQL(" AND ").join(where),
                                  sql.SQL(" ORDER BY created_at OFFSET %s LIMIT %s")])
            cur.execute(query, (*params, offset, size + 1))
            rows = cur.fetchall()
        jobs = [
            {
                "jobID": r["job_id"],
                "messages": {"messagesList": [{"eventId": e, "messageIndex": 0} for e in r["event_ids"]]},
                "status": "FAILED",
                "failureReason": r["failure_reason"] or "",
                "sessionId": r["session_id"],
                "actorId": r["actor_id"],
                **({"strategyId": r["strategy_id"]} if r["strategy_id"] else {}),
            }
            for r in rows[:size]
        ]
        out: dict[str, Any] = {"jobs": jobs}
        if len(rows) > size:
            out["nextToken"] = encode_token(offset + size)
        return out

    def start_extraction_job(self, memory_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Redrive a failed extraction job."""
        job_id = (body.get("extractionJob") or {}).get("jobId")
        require({"jobId": job_id}, "jobId")
        with self.db.tx() as cur:
            cur.execute(
                """UPDATE extraction_jobs SET status = 'PENDING', attempts = 0, failure_reason = NULL, not_before = now(), updated_at = now()
                   WHERE memory_id = %s AND job_id = %s AND status = 'FAILED' RETURNING job_id""",
                (memory_id, job_id),
            )
            if cur.fetchone() is None:
                raise ResourceNotFoundException(f"Failed extraction job {job_id} not found")
        return {"jobId": job_id}


def _failure(record_id: str, exc: Exception, request_identifier: str | None = None) -> dict[str, Any]:
    code = getattr(exc, "status", 500)
    out = {"memoryRecordId": record_id, "status": "FAILED", "errorCode": code, "errorMessage": str(exc)}
    if request_identifier:
        out["requestIdentifier"] = request_identifier
    return out


def _event_metadata_sql(filters: list[dict[str, Any]] | None) -> tuple[list[sql.Composable], list[Any]]:
    conditions: list[sql.Composable] = []
    params: list[Any] = []
    for f in filters or []:
        key = f["left"]["metadataKey"]
        op = f["operator"]
        if op == "EXISTS":
            conditions.append(sql.SQL("metadata ? %s"))
            params.append(key)
        elif op == "NOT_EXISTS":
            conditions.append(sql.SQL("NOT (metadata ? %s)"))
            params.append(key)
        elif op == "EQUALS_TO":
            value = ((f.get("right") or {}).get("metadataValue") or {}).get("stringValue")
            conditions.append(sql.SQL("metadata -> %s ->> 'stringValue' = %s"))
            params += [key, value]
        else:
            raise ValidationException(f"Unsupported event metadata operator: {op}")
    return conditions, params
