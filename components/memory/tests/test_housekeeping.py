"""Expired-event cleanup (eventExpiryDuration)."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture
def client(agentcore_env):
    from bedrock_agentcore.memory import MemoryClient

    return MemoryClient(region_name="cn-north-1")


def _count(db, memory_id):
    with db.tx() as cur:
        cur.execute("SELECT count(*) AS n FROM events WHERE memory_id = %s", (memory_id,))
        return cur.fetchone()["n"]


def test_expired_events_are_hidden_then_deleted(client, stack):
    mid = client.create_memory_and_wait(name="exp" + uuid.uuid4().hex[:10], strategies=[], event_expiry_days=3,
                                        poll_interval=1)["id"]
    now = datetime.now(timezone.utc)
    client.create_event(mid, "u1", "s1", [("old", "USER")], event_timestamp=now - timedelta(days=5))
    client.create_event(mid, "u1", "s1", [("new", "USER")], event_timestamp=now)

    texts = [e["payload"][0]["conversational"]["content"]["text"] for e in client.list_events(mid, "u1", "s1")]
    assert texts == ["new"], "expired events are hidden before cleanup runs"
    with stack["db"].tx() as cur:
        cur.execute("SELECT event_id FROM events WHERE memory_id = %s ORDER BY event_ts LIMIT 1", (mid,))
        old_id = cur.fetchone()["event_id"]
    import boto3
    from botocore.exceptions import ClientError

    gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    with pytest.raises(ClientError) as err:   # GetEvent hides it too, like ListEvents
        gmdp.get_event(memoryId=mid, actorId="u1", sessionId="s1", eventId=old_id)
    assert err.value.response["Error"]["Code"] == "ResourceNotFoundException"
    assert _count(stack["db"], mid) == 2

    worker = stack["worker"]
    batch = worker.settings.expiry_batch_size
    object.__setattr__(worker.settings, "expiry_batch_size", 1)  # exercise the batching loop
    try:
        assert worker.housekeeping() >= 1
    finally:
        object.__setattr__(worker.settings, "expiry_batch_size", batch)
    assert _count(stack["db"], mid) == 1
    assert worker.housekeeping() == 0, "nothing left to delete"
    client.delete_memory_and_wait(mid, poll_interval=1)
