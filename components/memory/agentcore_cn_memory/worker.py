"""Asynchronous long-term memory extraction (the equivalent of AgentCore's managed strategies)."""

from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from typing import Any

from . import strategies as strat
from .config import Settings
from .db import Database
from .engine import RecordStore
from .llm import ChatModel
from .serde import now

log = logging.getLogger(__name__)

_ROLES = {"USER": "user", "ASSISTANT": "assistant"}
_STALE_RUNNING = timedelta(minutes=15)
_HOUSEKEEPING_LOCK = 727275  # pg advisory lock id: one worker cleans up at a time


class ExtractionWorker:
    def __init__(self, db: Database, records: RecordStore, chat: ChatModel, settings: Settings):
        self.db = db
        self.records = records
        self.chat = chat
        self.settings = settings
        self._last_housekeeping = 0.0

    def run_forever(self) -> None:
        log.info("extraction worker started")
        while True:
            try:
                if not self.run_once():
                    time.sleep(self.settings.worker_poll_seconds)
                if time.time() - self._last_housekeeping > self.settings.housekeeping_seconds:
                    self.housekeeping()
            except Exception:
                log.exception("worker loop error")
                time.sleep(self.settings.worker_poll_seconds)

    def run_once(self) -> bool:
        """Process one due job. Returns False when the queue is empty."""
        job = self._claim()
        if job is None:
            return False
        try:
            self.process(job)
        except Exception as exc:
            log.exception("extraction job %s failed", job["job_id"])
            failed = job["attempts"] >= self.settings.worker_max_attempts
            with self.db.tx() as cur:
                cur.execute(
                    """UPDATE extraction_jobs SET status = %s, failure_reason = %s, updated_at = now(),
                           not_before = now() + make_interval(secs => %s) WHERE job_id = %s""",
                    ("FAILED" if failed else "PENDING", str(exc)[:1000], 30 * job["attempts"], job["job_id"]),
                )
        else:
            with self.db.tx() as cur:
                cur.execute("UPDATE extraction_jobs SET status = 'DONE', updated_at = now() WHERE job_id = %s", (job["job_id"],))
        return True

    def _claim(self) -> dict[str, Any] | None:
        with self.db.tx() as cur:
            cur.execute(
                """UPDATE extraction_jobs SET status = 'RUNNING', attempts = attempts + 1, updated_at = now()
                   WHERE job_id = (SELECT job_id FROM extraction_jobs WHERE status = 'PENDING' AND not_before <= now()
                                   ORDER BY not_before FOR UPDATE SKIP LOCKED LIMIT 1)
                   RETURNING *"""
            )
            return cur.fetchone()

    def housekeeping(self) -> int:
        """Delete events older than their memory's eventExpiryDuration and tidy the job queue.

        Reads already hide expired events; this reclaims storage. Deletes run in small batches so a large
        backlog never holds long locks, and an advisory lock keeps concurrent workers from duplicating work.
        Returns the number of expired events deleted.
        """
        self._last_housekeeping = time.time()
        with self.db.tx() as cur:
            # Transaction-scoped lock: released automatically on commit or rollback, so it can never leak
            # on a pooled connection. Batches below run on their own connections and commit independently.
            cur.execute("SELECT pg_try_advisory_xact_lock(%s) AS locked", (_HOUSEKEEPING_LOCK,))
            if not cur.fetchone()["locked"]:
                return 0
            deleted = self._delete_expired_events()
            cur.execute("DELETE FROM extraction_jobs WHERE status = 'DONE' AND updated_at < now() - interval '1 day'")
            cur.execute("UPDATE extraction_jobs SET status = 'PENDING' WHERE status = 'RUNNING' AND updated_at < %s",
                        (now() - _STALE_RUNNING,))
        if deleted:
            log.info("housekeeping deleted %d expired events", deleted)
        return deleted

    def _delete_expired_events(self) -> int:
        total = 0
        while True:
            with self.db.tx() as cur:
                cur.execute(
                    """DELETE FROM events WHERE ctid IN (
                           SELECT e.ctid FROM events e JOIN memories m ON e.memory_id = m.memory_id
                           WHERE e.event_ts < now() - make_interval(days => m.event_expiry_days)
                           LIMIT %s)""",
                    (self.settings.expiry_batch_size,),
                )
                n = cur.rowcount
            total += n
            if n < self.settings.expiry_batch_size:
                return total

    # ------------------------------------------------------------------ extraction

    def process(self, job: dict[str, Any]) -> None:
        with self.db.tx() as cur:
            cur.execute("SELECT * FROM memories WHERE memory_id = %s", (job["memory_id"],))
            memory = cur.fetchone()
            if memory is None:
                return
            if job.get("payload") is not None:      # IngestData: content carried by the job, no stored event
                events = [{"payload": job["payload"]}]
            else:
                cur.execute(
                    "SELECT * FROM events WHERE memory_id = %s AND event_id = ANY(%s) ORDER BY event_ts, event_id",
                    (job["memory_id"], job["event_ids"]),
                )
                events = cur.fetchall()
        messages = _messages(events)
        if not messages:
            return
        done = set(job.get("done_strategies") or [])
        for strategy in memory["strategies"]:
            if job["strategy_id"] and strategy["strategyId"] != job["strategy_id"]:
                continue
            if strategy["strategyId"] in done:   # finished in an earlier attempt: a retry must not write it twice
                continue
            variables = {
                **(job["namespace_vars"] or {}),
                "actorId": job["actor_id"],
                "sessionId": job["session_id"],
                "memoryStrategyId": strategy["strategyId"],
                "strategyId": strategy["strategyId"],
            }
            self._apply(memory["memory_id"], strategy, messages, variables)
            with self.db.tx() as cur:
                cur.execute("UPDATE extraction_jobs SET done_strategies = array_append(done_strategies, %s), "
                            "updated_at = now() WHERE job_id = %s", (strategy["strategyId"], job["job_id"]))

    def _apply(self, memory_id: str, strategy: dict[str, Any], messages: list[dict[str, str]], variables: dict[str, str]) -> None:
        stype = strat.effective_type(strategy)
        namespaces = [strat.resolve_namespace(t, variables) for t in strategy.get("namespaceTemplates") or strategy["namespaces"]]
        expiry = strategy.get("recordExpiryDurationDays")
        sid = strategy["strategyId"]

        if stype in (strat.SEMANTIC, strat.USER_PREFERENCE):
            base = strat.SEMANTIC_INSTRUCTIONS if stype == strat.SEMANTIC else strat.USER_PREFERENCE_INSTRUCTIONS
            instructions = "\n".join(filter(None, [base, strat.appended_prompt(strategy, "extraction"), strat.appended_prompt(strategy, "consolidation")]))
            for ns in namespaces:
                self.records.extract(memory_id, messages, ns, sid, instructions, expiry)
        elif stype == strat.SUMMARIZATION:
            for ns in namespaces:
                self._summarize(memory_id, strategy, ns, messages, expiry)
        elif stype == strat.EPISODIC:
            self._episode(memory_id, strategy, namespaces, messages, variables, expiry)
        else:
            log.warning("strategy %s (%s) is not executed by this service", sid, stype)

    def _summarize(self, memory_id: str, strategy: dict[str, Any], ns: str, messages: list[dict[str, str]], expiry) -> None:
        sid = strategy["strategyId"]
        existing = [r for r in self.records.list(memory_id, 10, None, ns, sid, None) if r["namespaces"] == [ns]]
        previous = existing[0]["content"]["text"] if existing else ""
        prompt = "\n".join(filter(None, [strat.SUMMARY_PROMPT, strat.appended_prompt(strategy, "consolidation")]))
        summary = self.chat.complete(prompt, f"Existing summary:\n{previous or '(none)'}\n\nNew messages:\n{_transcript(messages)}")
        if not summary:
            return
        if existing:
            self.records.update(memory_id, existing[0]["memoryRecordId"], summary, None, None, None, None)
        else:
            self.records.add_raw(memory_id, summary, [ns], sid, expiry_days=expiry)

    def _episode(self, memory_id: str, strategy: dict[str, Any], namespaces: list[str], messages, variables, expiry) -> None:
        """Maintain one episode per session. Extraction runs per debounce batch, so later batches of the same session
        are merged into its episode instead of adding new ones. That needs a session-scoped namespace (the default
        `.../sessions/{sessionId}` or any template containing `{sessionId}`); otherwise each batch adds an episode."""
        sid = strategy["strategyId"]
        prompt = "\n".join(filter(None, [strat.EPISODE_PROMPT, strat.appended_prompt(strategy, "extraction")]))
        templates = strategy.get("namespaceTemplates") or strategy.get("namespaces") or []
        session_scoped = bool(templates) and all("{sessionId}" in t for t in templates)
        existing = []
        if session_scoped:
            existing = [r for r in self.records.list(memory_id, 10, None, namespaces[0], sid, None)
                        if r["namespaces"] == [namespaces[0]]]
        previous = existing[0]["content"]["text"] if existing else ""
        episode = self.chat.complete(
            prompt, f"Existing episode for this session:\n{previous or '(none)'}\n\nNew messages:\n{_transcript(messages)}")
        if not episode:
            return
        for ns in namespaces:
            current = existing
            if session_scoped and ns != namespaces[0]:
                current = [r for r in self.records.list(memory_id, 10, None, ns, sid, None) if r["namespaces"] == [ns]]
            if current:
                self.records.update(memory_id, current[0]["memoryRecordId"], episode, None, None, None, None)
            else:
                self.records.add_raw(memory_id, episode, [ns], sid, expiry_days=expiry)

        # Reflection: distil reusable insights from this actor's recent episodes into the reflection namespace(s).
        for template in strat.reflection_namespaces(strategy):
            reflection_ns = strat.resolve_namespace(template, variables)
            # Segment-aligned scopes use namespacePath so the lookup stays a prefix match under MEMORY_NAMESPACE_MATCH=exact.
            recent = [r for scope in strat.actor_scopes(strategy.get("namespaces"), variables)
                      for r in (self.records.list(memory_id, 20, None, scope, sid, None) if scope.endswith("/")
                                else self.records.list(memory_id, 20, scope, None, sid, None))
                      if reflection_ns not in r["namespaces"]][:5]
            if not recent:
                continue
            reflect_prompt = "\n".join(filter(None, [strat.REFLECTION_PROMPT, strat.appended_prompt(strategy, "reflection")]))
            existing = [r["content"]["text"] for r in self.records.list(memory_id, 50, None, reflection_ns, sid, None)
                        if r["namespaces"] == [reflection_ns]]
            episodes = "\n\n---\n\n".join(r["content"]["text"] for r in recent)
            insights = self.chat.complete(
                reflect_prompt, f"Existing insights:\n{chr(10).join(existing) or '(none)'}\n\nRecent episodes:\n{episodes}")
            # Stored verbatim, one record per line: routing them through mem0's (English) extraction prompt rewrote
            # them in English and added framing, and mem0 OSS 2.x is ADD-only so it would not de-duplicate anyway.
            for line in (insights or "").splitlines():
                insight = line.strip().lstrip("-*• ").strip()
                if insight and insight not in existing:
                    self.records.add_raw(memory_id, insight, [reflection_ns], sid, expiry_days=expiry)
                    existing.append(insight)


def _messages(events: list[dict[str, Any]]) -> list[dict[str, str]]:
    out = []
    for event in events:
        for item in event["payload"]:
            if "json" in item:                    # IngestData json content: give it to the strategies as text
                text = _clip(json.dumps((item["json"] or {}).get("content"), ensure_ascii=False))
                out.append({"role": "user", "content": f"[json] {text}"})
                continue
            conv = item.get("conversational")
            if not conv:
                continue
            text = _unwrap((conv.get("content") or {}).get("text") or "")
            role = _ROLES.get(conv.get("role"), "assistant")
            if conv.get("role") not in _ROLES:
                text = f"[{conv.get('role', 'OTHER').lower()}] {text}"
            if text:
                out.append({"role": role, "content": text})
    return out


def _unwrap(text: str) -> str:
    """Strands' AgentCoreMemorySessionManager stores each turn as a JSON SessionMessage
    (`{"message": {"role", "content": [{"text": ...}]}, ...}`): extract the plain text for the extraction prompts."""
    if not text.startswith("{"):
        return text
    try:
        message = json.loads(text).get("message")
    except (ValueError, AttributeError):
        return text
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return text
    parts = []
    for block in message["content"]:
        if not isinstance(block, dict):
            continue
        if isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block.get("toolUse"), dict):
            use = block["toolUse"]
            parts.append(f"[tool call] {use.get('name', '')}({_clip(json.dumps(use.get('input', {}), ensure_ascii=False))})")
        elif isinstance(block.get("toolResult"), dict):
            # Native AgentCore extracts facts from tool results too (e.g. customer profile, order details).
            result = block["toolResult"]
            items = [c.get("text") if isinstance(c.get("text"), str) else json.dumps(c.get("json"), ensure_ascii=False)
                     for c in result.get("content") or [] if isinstance(c, dict) and ("text" in c or "json" in c)]
            parts.append(f"[tool result{' (error)' if result.get('status') == 'error' else ''}] {_clip(' '.join(items))}")
    return "\n".join(parts)


_TOOL_TEXT_LIMIT = 2000  # characters of a tool call / result kept for extraction


def _clip(text: str) -> str:
    return text if len(text) <= _TOOL_TEXT_LIMIT else text[:_TOOL_TEXT_LIMIT] + " …"


def _transcript(messages: list[dict[str, str]]) -> str:
    return "\n".join(f"{m['role']}: {m['content']}" for m in messages)
