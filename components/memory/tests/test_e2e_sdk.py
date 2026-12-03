"""Unmodified bedrock-agentcore SDK / boto3 code talking to the China memory service through agentcore-cn."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError

from conftest import drain


@pytest.fixture
def client(agentcore_env):
    from bedrock_agentcore.memory import MemoryClient

    return MemoryClient(region_name="cn-north-1")


@pytest.fixture
def memory(client):
    name = "m" + uuid.uuid4().hex[:12]
    created = client.create_memory_and_wait(
        name=name,
        strategies=[
            {"semanticMemoryStrategy": {"name": "facts", "namespaces": ["/facts/{actorId}/"]}},
            {"userPreferenceMemoryStrategy": {"name": "prefs", "namespaces": ["/prefs/{actorId}/"]}},
            {"summaryMemoryStrategy": {"name": "summary", "namespaces": ["/summaries/{actorId}/{sessionId}/"]}},
        ],
        event_expiry_days=30,
        poll_interval=1,
    )
    yield created
    client.delete_memory_and_wait(created["id"], poll_interval=1)


def test_create_memory_shape(memory, agentcore_env):
    assert memory["status"] == "ACTIVE"
    assert memory["arn"] == f"arn:aws-cn:bedrock-agentcore:cn-north-1:123456789012:memory/{memory['id']}"
    types = {s["type"] for s in memory["strategies"]}
    assert types == {"SEMANTIC", "USER_PREFERENCE", "SUMMARIZATION"}


def test_short_term_events_and_turns(client, memory):
    mid = memory["id"]
    base = datetime.now(timezone.utc)
    client.create_event(mid, "user/alice", "s1", [("Hi, I am Alice", "USER"), ("Hello Alice!", "ASSISTANT")], event_timestamp=base)
    client.create_event(mid, "user/alice", "s1", [("I like green tea", "USER"), ("Noted.", "ASSISTANT")], event_timestamp=base + timedelta(seconds=1))

    events = client.list_events(mid, "user/alice", "s1")
    assert len(events) == 2
    assert events[0]["eventTimestamp"] > events[1]["eventTimestamp"], "newest first, like the native API"
    assert events[0]["payload"][0]["conversational"]["content"]["text"] == "I like green tea"

    turns = client.get_last_k_turns(mid, "user/alice", "s1", k=2)
    assert len(turns) == 2

    gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    assert gmdp.list_actors(memoryId=mid)["actorSummaries"] == [{"actorId": "user/alice"}]
    assert [s["sessionId"] for s in gmdp.list_sessions(memoryId=mid, actorId="user/alice")["sessionSummaries"]] == ["s1"]

    page = gmdp.list_events(memoryId=mid, actorId="user/alice", sessionId="s1", maxResults=1)
    assert len(page["events"]) == 1 and page["nextToken"]
    rest = gmdp.list_events(memoryId=mid, actorId="user/alice", sessionId="s1", maxResults=1, nextToken=page["nextToken"])
    assert rest["events"][0]["eventId"] != page["events"][0]["eventId"]


def test_branches(client, memory):
    mid = memory["id"]
    base = datetime.now(timezone.utc)
    root = client.create_event(mid, "bob", "s1", [("plan a trip", "USER")], event_timestamp=base)
    client.create_event(mid, "bob", "s1", [("to Beijing", "USER")], event_timestamp=base + timedelta(seconds=1))
    client.fork_conversation(mid, "bob", "s1", root["eventId"], "alt", [("to Shanghai instead", "USER")],
                             event_timestamp=base + timedelta(seconds=2))

    alt = client.list_events(mid, "bob", "s1", branch_name="alt")
    assert [e["payload"][0]["conversational"]["content"]["text"] for e in alt] == ["to Shanghai instead"]
    with_parent = client.list_events(mid, "bob", "s1", branch_name="alt", include_parent_branches=True)
    assert [e["payload"][0]["conversational"]["content"]["text"] for e in with_parent] == ["to Shanghai instead", "plan a trip"]
    names = {b["name"] for b in client.list_branches(mid, "bob", "s1")}
    assert "alt" in names


def test_long_term_extraction_and_retrieval(client, memory, agentcore_env):
    mid = memory["id"]
    client.create_event(mid, "carol", "s9", [("I prefer answers in Chinese", "USER"), ("好的", "ASSISTANT")])
    client.create_event(mid, "carol", "s9", [("My company is in Ningxia", "USER"), ("Got it", "ASSISTANT")])
    assert drain(agentcore_env["worker"]) == 1, "events of one session are extracted in a single debounced job"

    facts = client.retrieve_memories(mid, "/facts/carol/", "where is the company")
    assert facts and "Ningxia" in facts[0]["content"]["text"]
    assert facts[0]["memoryRecordId"].startswith("mem-") and len(facts[0]["memoryRecordId"]) >= 40
    prefs = client.retrieve_memories(mid, "/prefs/carol/", "language preference")
    assert any("Chinese" in r["content"]["text"] for r in prefs)

    summaries = client.retrieve_memories(mid, "/summaries/carol/s9/", "summary", top_k=5)
    assert len(summaries) == 1 and summaries[0]["content"]["text"].startswith("SUMMARY:")

    # a second batch updates the single session summary instead of adding another
    client.create_event(mid, "carol", "s9", [("Also I use Strands Agents", "USER")])
    drain(agentcore_env["worker"])
    summaries = client.retrieve_memories(mid, "/summaries/carol/s9/", "summary", top_k=5)
    assert len(summaries) == 1 and "Strands" in summaries[0]["content"]["text"]


def test_memory_session_manager(agentcore_env, memory):
    from bedrock_agentcore.memory import MemorySessionManager
    from bedrock_agentcore.memory.constants import ConversationalMessage, MessageRole

    manager = MemorySessionManager(memory_id=memory["id"], region_name="cn-north-1")
    session = manager.create_memory_session(actor_id="dave", session_id="sess-1")
    session.add_turns([ConversationalMessage("I drive a Tesla", MessageRole.USER), ConversationalMessage("Nice", MessageRole.ASSISTANT)])
    drain(agentcore_env["worker"])
    hits = session.search_long_term_memories(query="what car", namespace_prefix="/facts/dave/", top_k=3)
    assert hits and "Tesla" in hits[0]["content"]["text"]
    assert session.get_last_k_turns(k=1)


def test_records_crud_namespaces_and_metadata(agentcore_env, memory):
    mid = memory["id"]
    gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    now = datetime.now(timezone.utc)
    created = gmdp.batch_create_memory_records(
        memoryId=mid,
        records=[
            {"requestIdentifier": "r1", "namespaces": ["/kb/team-a/"], "content": {"text": "deploy to cn-north-1 on fridays"},
             "timestamp": now, "metadata": {"env": {"stringValue": "prod"}, "priority": {"numberValue": 5}}},
            {"requestIdentifier": "r2", "namespaces": ["/kb/team-a/sub/"], "content": {"text": "use ECR mirror for images"},
             "timestamp": now, "metadata": {"env": {"stringValue": "dev"}}},
            {"requestIdentifier": "r3", "namespaces": ["/kb/team-ab/"], "content": {"text": "unrelated sibling namespace"}, "timestamp": now},
        ],
    )
    assert not created["failedRecords"] and len(created["successfulRecords"]) == 3
    ids = {r["requestIdentifier"]: r["memoryRecordId"] for r in created["successfulRecords"]}

    prefix = gmdp.list_memory_records(memoryId=mid, namespace="/kb/team-a")["memoryRecordSummaries"]
    assert {r["memoryRecordId"] for r in prefix} == set(ids.values()), "namespace is a plain string prefix"
    path = gmdp.list_memory_records(memoryId=mid, namespacePath="/kb/team-a/")["memoryRecordSummaries"]
    assert {r["memoryRecordId"] for r in path} == {ids["r1"], ids["r2"]}, "namespacePath respects path segments"

    filtered = gmdp.retrieve_memory_records(
        memoryId=mid, namespace="/kb/",
        searchCriteria={"searchQuery": "deploy", "metadataFilters": [
            {"left": {"metadataKey": "env"}, "operator": "EQUALS_TO", "right": {"metadataValue": {"stringValue": "prod"}}}]},
    )["memoryRecordSummaries"]
    assert [r["memoryRecordId"] for r in filtered] == [ids["r1"]]
    assert filtered[0]["metadata"]["priority"] == {"numberValue": 5.0}
    numeric = gmdp.list_memory_records(memoryId=mid, namespace="/kb/", metadataFilters=[
        {"left": {"metadataKey": "priority"}, "operator": "GREATER_THAN", "right": {"metadataValue": {"numberValue": 3}}}])
    assert [r["memoryRecordId"] for r in numeric["memoryRecordSummaries"]] == [ids["r1"]]
    missing = gmdp.list_memory_records(memoryId=mid, namespace="/kb/", metadataFilters=[
        {"left": {"metadataKey": "env"}, "operator": "NOT_EXISTS"}])
    assert [r["memoryRecordId"] for r in missing["memoryRecordSummaries"]] == [ids["r3"]]

    # several conditions on one key are ANDed (a range), including a repeated operator
    def priority(*conds):
        return [{"left": {"metadataKey": "priority"}, "operator": op, "right": {"metadataValue": {"numberValue": n}}} for op, n in conds]
    ranges = [
        ((("GREATER_THAN", 3), ("LESS_THAN", 10)), [ids["r1"]]),
        ((("GREATER_THAN", 6), ("LESS_THAN", 10)), []),  # the first condition is not dropped
        ((("GREATER_THAN", 6), ("GREATER_THAN", 1)), []),  # nor is a repeated operator
    ]
    for conds, expected in ranges:
        listed_range = gmdp.list_memory_records(memoryId=mid, namespace="/kb/", metadataFilters=priority(*conds))
        assert [r["memoryRecordId"] for r in listed_range["memoryRecordSummaries"]] == expected, conds
        searched_range = gmdp.retrieve_memory_records(memoryId=mid, namespace="/kb/", searchCriteria={
            "searchQuery": "deploy", "metadataFilters": priority(*conds)})
        assert [r["memoryRecordId"] for r in searched_range["memoryRecordSummaries"]] == expected, conds
    exists_and_value = gmdp.list_memory_records(memoryId=mid, namespace="/kb/", metadataFilters=[
        {"left": {"metadataKey": "env"}, "operator": "EQUALS_TO", "right": {"metadataValue": {"stringValue": "dev"}}},
        {"left": {"metadataKey": "env"}, "operator": "EXISTS"}])
    assert [r["memoryRecordId"] for r in exists_and_value["memoryRecordSummaries"]] == [ids["r2"]]

    gmdp.batch_update_memory_records(memoryId=mid, records=[{"memoryRecordId": ids["r1"], "timestamp": now, "content": {"text": "deploy on thursdays"}}])
    assert gmdp.get_memory_record(memoryId=mid, memoryRecordId=ids["r1"])["memoryRecord"]["content"]["text"] == "deploy on thursdays"

    deleted = gmdp.batch_delete_memory_records(memoryId=mid, records=[{"memoryRecordId": ids["r2"]}])
    assert deleted["successfulRecords"][0]["memoryRecordId"] == ids["r2"]
    gmdp.delete_memory_record(memoryId=mid, memoryRecordId=ids["r3"])
    with pytest.raises(ClientError) as err:
        gmdp.get_memory_record(memoryId=mid, memoryRecordId=ids["r3"])
    assert err.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_memory_arn_accepted_and_errors(agentcore_env, memory):
    gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    gmdp.create_event(memoryId=memory["arn"], actorId="erin", sessionId="s1", eventTimestamp=datetime.now(timezone.utc),
                      payload=[{"blob": {"k": "v"}}], extractionMode="SKIP")
    events = gmdp.list_events(memoryId=memory["arn"], actorId="erin", sessionId="s1")["events"]
    assert events[0]["payload"] == [{"blob": {"k": "v"}}]

    with pytest.raises(ClientError) as err:
        gmdp.list_events(memoryId="missing-0000000000", actorId="x", sessionId="y")
    assert err.value.response["Error"]["Code"] == "ResourceNotFoundException"
    control = boto3.client("bedrock-agentcore-control", region_name="cn-north-1")
    with pytest.raises(ClientError) as err:
        control.create_memory(name=memory["name"], eventExpiryDuration=30)
    # native returns ValidationException ("already exists"), which the SDK's create_or_get_memory depends on
    assert err.value.response["Error"]["Code"] == "ValidationException"
    with pytest.raises(ClientError) as err:
        control.create_memory(name="bad-name!", eventExpiryDuration=30)
    assert err.value.response["Error"]["Code"] == "ValidationException"


def test_update_memory_strategies(agentcore_env, memory):
    control = boto3.client("bedrock-agentcore-control", region_name="cn-north-1")
    summary_id = next(s["strategyId"] for s in memory["strategies"] if s["type"] == "SUMMARIZATION")
    updated = control.update_memory(
        memoryId=memory["id"],
        memoryStrategies={
            "addMemoryStrategies": [{"customMemoryStrategy": {"name": "custom", "configuration": {"semanticOverride": {
                "extraction": {"appendToPrompt": "Only keep product names", "modelId": "chat-model"}}}}}],
            "deleteMemoryStrategies": [{"memoryStrategyId": summary_id}],
        },
    )["memory"]
    by_name = {s["name"]: s for s in updated["strategies"]}
    assert "summary" not in by_name
    custom = by_name["custom"]
    assert custom["type"] == "CUSTOM" and custom["configuration"]["type"] == "SEMANTIC_OVERRIDE"
    assert custom["configuration"]["extraction"]["customExtractionConfiguration"]["semanticExtractionOverride"]["appendToPrompt"] == "Only keep product names"
    listed = control.list_memories()["memories"]
    assert memory["id"] in {m["id"] for m in listed}


def test_modify_strategy_configuration(agentcore_env, memory):
    """UpdateMemory modifyMemoryStrategies with a botocore-shaped configuration (per stage) replaces only that stage."""
    control = boto3.client("bedrock-agentcore-control", region_name="cn-north-1")
    added = control.update_memory(memoryId=memory["id"], memoryStrategies={"addMemoryStrategies": [{"customMemoryStrategy": {
        "name": "tunable", "configuration": {"semanticOverride": {
            "extraction": {"appendToPrompt": "v1 extraction", "modelId": "chat-model"},
            "consolidation": {"appendToPrompt": "v1 consolidation", "modelId": "chat-model"}}}}}]})["memory"]
    strategy_id = next(s["strategyId"] for s in added["strategies"] if s["name"] == "tunable")
    updated = control.update_memory(memoryId=memory["id"], memoryStrategies={"modifyMemoryStrategies": [{
        "memoryStrategyId": strategy_id,
        "configuration": {"extraction": {"customExtractionConfiguration": {"semanticExtractionOverride": {
            "appendToPrompt": "v2 extraction", "modelId": "chat-model"}}}}}]})["memory"]
    cfg = next(s for s in updated["strategies"] if s["strategyId"] == strategy_id)["configuration"]
    assert cfg["type"] == "SEMANTIC_OVERRIDE"
    assert cfg["extraction"]["customExtractionConfiguration"]["semanticExtractionOverride"]["appendToPrompt"] == "v2 extraction"
    assert cfg["consolidation"]["customConsolidationConfiguration"]["semanticConsolidationOverride"]["appendToPrompt"] == "v1 consolidation"
    # a built-in episodic strategy: change where reflection insights go
    episodic = control.update_memory(memoryId=memory["id"], memoryStrategies={"addMemoryStrategies": [{"episodicMemoryStrategy": {
        "name": "episodes", "namespaces": ["/episodes/{actorId}/{sessionId}"]}}]})["memory"]
    episodic_id = next(s["strategyId"] for s in episodic["strategies"] if s["name"] == "episodes")
    moved = control.update_memory(memoryId=memory["id"], memoryStrategies={"modifyMemoryStrategies": [{
        "memoryStrategyId": episodic_id,
        "configuration": {"reflection": {"episodicReflectionConfiguration": {"namespaces": ["/insights/{actorId}"]}}}}]})["memory"]
    reflection = next(s for s in moved["strategies"] if s["strategyId"] == episodic_id)["configuration"]["reflection"]
    assert reflection["episodicReflectionConfiguration"]["namespaces"] == ["/insights/{actorId}"]
    # selfManagedConfiguration cannot turn an override strategy into a self-managed one
    with pytest.raises(ClientError) as err:
        control.update_memory(memoryId=memory["id"], memoryStrategies={"modifyMemoryStrategies": [{
            "memoryStrategyId": strategy_id, "configuration": {"selfManagedConfiguration": {"historicalContextWindowSize": 5}}}]})
    assert err.value.response["Error"]["Code"] == "ValidationException"
    # ... nor a built-in strategy
    with pytest.raises(ClientError) as err:
        control.update_memory(memoryId=memory["id"], memoryStrategies={"modifyMemoryStrategies": [{
            "memoryStrategyId": episodic_id, "configuration": {"selfManagedConfiguration": {"historicalContextWindowSize": 5}}}]})
    assert err.value.response["Error"]["Code"] == "ValidationException"
    # a self-managed custom strategy takes selfManagedConfiguration (stored only)
    own = control.update_memory(memoryId=memory["id"], memoryStrategies={"addMemoryStrategies": [{"customMemoryStrategy": {
        "name": "own", "configuration": {"selfManagedConfiguration": {
            "invocationConfiguration": {"topicArn": "example-topic", "payloadDeliveryBucketName": "example-bucket"}}}}}]})["memory"]
    own_id = next(s["strategyId"] for s in own["strategies"] if s["name"] == "own")
    tuned = control.update_memory(memoryId=memory["id"], memoryStrategies={"modifyMemoryStrategies": [{
        "memoryStrategyId": own_id, "configuration": {"selfManagedConfiguration": {"historicalContextWindowSize": 5}}}]})["memory"]
    own_cfg = next(s for s in tuned["strategies"] if s["strategyId"] == own_id)["configuration"]
    assert own_cfg["type"] == "SELF_MANAGED" and own_cfg["selfManagedConfiguration"]["historicalContextWindowSize"] == 5


def test_create_or_get_memory_returns_existing(client):
    """A fresh Runtime microVM calls create_or_get_memory again: it must return the existing memory."""
    name = "cog" + uuid.uuid4().hex[:10]
    first = client.create_or_get_memory(name=name, strategies=[], event_expiry_days=7)
    again = client.create_or_get_memory(name=name, strategies=[], event_expiry_days=7)
    assert again["id"] == first["id"]
    client.delete_memory_and_wait(first["id"], poll_interval=1)


def test_episodic_reflection_with_custom_namespaces(client, agentcore_env):
    """Reflection must find the actor's episodes under custom namespaces and write to the reflection namespace."""
    created = client.create_memory_and_wait(
        name="ep" + uuid.uuid4().hex[:10],
        strategies=[{"episodicMemoryStrategy": {
            "name": "episodes",
            "namespaces": ["/episodes/{actorId}/{sessionId}"],
            "reflectionConfiguration": {"namespaces": ["/episodes/{actorId}"]},
        }}],
        event_expiry_days=7,
        poll_interval=1,
    )
    mid = created["id"]
    try:
        client.create_event(mid, "frank", "s1", [("Book a flight to Beijing", "USER"), ("Booked CA1234", "ASSISTANT")])
        client.create_event(mid, "frank", "s2", [("Book a hotel in Shanghai", "USER"), ("Booked the Peninsula", "ASSISTANT")])
        drain(agentcore_env["worker"])

        gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
        records = gmdp.list_memory_records(memoryId=mid, namespace="/episodes/frank")["memoryRecordSummaries"]
        assert {tuple(r["namespaces"]) for r in records} >= {("/episodes/frank/s1",), ("/episodes/frank/s2",)}
        assert any(r["namespaces"] == ["/episodes/frank"] for r in records), "reflection insight in the reflection namespace"
    finally:
        client.delete_memory_and_wait(mid, poll_interval=1)


def test_one_episode_per_session_across_batches(client, agentcore_env):
    """Extraction runs per debounce batch; later batches of a session update its episode instead of adding one."""
    mid = client.create_memory_and_wait(
        name="eps" + uuid.uuid4().hex[:10],
        strategies=[{"episodicMemoryStrategy": {"name": "episodes", "namespaces": ["/episodes/{actorId}/{sessionId}"]}}],
        event_expiry_days=7, poll_interval=1)["id"]
    try:
        client.create_event(mid, "gina", "s1", [("Book a flight to Beijing", "USER"), ("Booked CA1234", "ASSISTANT")])
        drain(agentcore_env["worker"])
        client.create_event(mid, "gina", "s1", [("Also a hotel near the airport", "USER"), ("Booked", "ASSISTANT")])
        drain(agentcore_env["worker"])
        gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
        records = gmdp.list_memory_records(memoryId=mid, namespace="/episodes/gina/s1")["memoryRecordSummaries"]
        assert len([r for r in records if r["namespaces"] == ["/episodes/gina/s1"]]) == 1
    finally:
        client.delete_memory_and_wait(mid, poll_interval=1)


def test_retry_does_not_rewrite_finished_strategies(client, agentcore_env, monkeypatch):
    """A job that fails in one strategy is retried without re-running the strategies that already succeeded."""
    worker = agentcore_env["worker"]
    mid = client.create_memory_and_wait(
        name="rty" + uuid.uuid4().hex[:10],
        strategies=[
            {"episodicMemoryStrategy": {"name": "episodes", "namespaces": ["/log/{actorId}"]}},   # not session-scoped: appends
            {"summaryMemoryStrategy": {"name": "summary", "namespaces": ["/sum/{actorId}/{sessionId}"]}},
        ],
        event_expiry_days=7, poll_interval=1)["id"]
    original, calls = worker._summarize, {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("model throttled")
        return original(*args, **kwargs)

    monkeypatch.setattr(worker, "_summarize", flaky)
    try:
        client.create_event(mid, "hank", "s1", [("I prefer aisle seats", "USER"), ("Noted", "ASSISTANT")])
        assert worker.run_once()                               # first attempt: episode written, summary fails
        with agentcore_env["db"].tx() as cur:
            cur.execute("UPDATE extraction_jobs SET not_before = now() WHERE memory_id = %s", (mid,))
        drain(worker)                                          # retry
        gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
        episodes = gmdp.list_memory_records(memoryId=mid, namespace="/log/hank")["memoryRecordSummaries"]
        summaries = gmdp.list_memory_records(memoryId=mid, namespace="/sum/hank/s1")["memoryRecordSummaries"]
        assert len(episodes) == 1, "episode strategy must not run again on retry"
        assert len(summaries) == 1
    finally:
        client.delete_memory_and_wait(mid, poll_interval=1)


def test_list_memory_records_pages_are_stable(agentcore_env, memory):
    """Pages come from the newest-first order of the whole scope, so paging visits every record exactly once."""
    gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    now = datetime.now(timezone.utc)
    gmdp.batch_create_memory_records(memoryId=memory["id"], records=[
        {"requestIdentifier": f"r{i}", "namespaces": ["/paging/x"], "content": {"text": f"fact {i}"},
         "timestamp": now - timedelta(minutes=i)} for i in range(12)])
    seen, token = [], None
    while True:
        kwargs = {"nextToken": token} if token else {}
        page = gmdp.list_memory_records(memoryId=memory["id"], namespace="/paging/x", maxResults=5, **kwargs)
        seen += [r["content"]["text"] for r in page["memoryRecordSummaries"]]
        token = page.get("nextToken")
        if not token:
            break
    assert sorted(seen) == sorted(f"fact {i}" for i in range(12)) and len(seen) == 12


def test_ingest_data_goes_to_long_term_only(agentcore_env, memory):
    """IngestData (native behaviour, verified in us-east-1): no event / actor / session is stored; the strategies
    extract long-term records from the content; clientToken makes the call idempotent; json content is accepted."""
    gmdp = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    mid = memory["id"]
    resp = gmdp.ingest_data(
        memoryId=mid, actorId="ivy", contentTimestamp=datetime.now(timezone.utc), clientToken="tok-ivy-1",
        source={"inline": {"payload": [
            {"conversational": {"role": "USER", "content": {"text": "I only accept SF Express deliveries"}}},
            {"json": {"content": {"crm": {"tier": "gold"}}}},
        ]}},
    )
    assert resp["ResponseMetadata"]["HTTPStatusCode"] == 202 and resp["sessionId"]
    again = gmdp.ingest_data(memoryId=mid, actorId="ivy", contentTimestamp=datetime.now(timezone.utc), clientToken="tok-ivy-1",
                             source={"inline": {"payload": [{"conversational": {"role": "USER", "content": {"text": "x"}}}]}})
    assert again["sessionId"] == resp["sessionId"], "same clientToken returns the first call's session"

    actors = [a["actorId"] for a in gmdp.list_actors(memoryId=mid)["actorSummaries"]]
    assert "ivy" not in actors, "ingested content is not short-term memory"

    assert drain(agentcore_env["worker"]) == 1, "one extraction job (the idempotent retry did not add one)"
    facts = gmdp.list_memory_records(memoryId=mid, namespace="/facts/ivy/")["memoryRecordSummaries"]
    texts = " | ".join(r["content"]["text"] for r in facts)
    assert "SF Express" in texts and "gold" in texts, texts


def test_ingest_data_validation(agentcore_env, memory):
    from agentcore_cn_memory.errors import ValidationException
    from agentcore_cn_memory.service import MemoryService

    svc = MemoryService.__new__(MemoryService)   # validation happens before any database access
    for body in ({"actorId": "a", "contentTimestamp": 1, "source": {"inline": {"payload": []}}},
                 {"actorId": "a", "contentTimestamp": 1, "source": {"inline": {"payload": [{"blob": "x"}]}}},
                 {"actorId": "a", "contentTimestamp": 1}):
        with pytest.raises(ValidationException):
            svc.ingest_data(memory["id"], body)


def test_list_events_metadata_filter_and_extraction_job_filters(memory, agentcore_env):
    """Covers the composed WHERE clauses: event metadata filters and the extraction-job column filters."""
    data = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    mid, now = memory["id"], datetime.now(timezone.utc)
    for i, tier in enumerate(["gold", "silver"]):
        data.create_event(memoryId=mid, actorId="meta", sessionId="s-meta", eventTimestamp=now + timedelta(seconds=i),
                          payload=[{"conversational": {"role": "USER", "content": {"text": f"tier {tier}"}}}],
                          metadata={"tier": {"stringValue": tier}})
    def ids(filters):
        return [e["metadata"]["tier"]["stringValue"] for e in data.list_events(
            memoryId=mid, actorId="meta", sessionId="s-meta", filter={"eventMetadata": filters})["events"]]
    gold = {"left": {"metadataKey": "tier"}, "operator": "EQUALS_TO", "right": {"metadataValue": {"stringValue": "gold"}}}
    assert ids([gold]) == ["gold"]
    assert sorted(ids([{"left": {"metadataKey": "tier"}, "operator": "EXISTS"}])) == ["gold", "silver"]
    assert ids([{"left": {"metadataKey": "tier"}, "operator": "NOT_EXISTS"}]) == []
    jobs = data.list_memory_extraction_jobs(memoryId=mid, filter={"actorId": "meta", "sessionId": "s-meta"})
    assert jobs["jobs"] == []   # only FAILED jobs are listed
