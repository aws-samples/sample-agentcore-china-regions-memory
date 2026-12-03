"""Unmodified langgraph-checkpoint-aws (AgentCoreMemorySaver / AgentCoreMemoryStore) against the China memory service.

Skipped unless langgraph-checkpoint-aws is installed (it is not a test dependency of the service).
"""

from __future__ import annotations

import uuid

import pytest

from conftest import drain

pytest.importorskip("langgraph_checkpoint_aws")

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402
from langgraph.graph import START, MessagesState, StateGraph  # noqa: E402
from langgraph.store.base import BaseStore  # noqa: E402


@pytest.fixture
def memory_id(agentcore_env):
    from bedrock_agentcore.memory import MemoryClient

    client = MemoryClient(region_name="cn-north-1")
    created = client.create_memory_and_wait(
        name="lg" + uuid.uuid4().hex[:12],
        strategies=[{"semanticMemoryStrategy": {"name": "facts", "namespaces": ["/users/{actorId}/facts"]}}],
        event_expiry_days=7,
        poll_interval=1,
    )
    yield created["id"]
    client.delete_memory_and_wait(created["id"], poll_interval=1)


def _graph(memory_id, replies, checkpoint_format="legacy", max_results=100):
    from langgraph_checkpoint_aws import AgentCoreMemorySaver, AgentCoreMemoryStore

    llm = GenericFakeChatModel(messages=iter(AIMessage(r) for r in replies))

    def agent(state: MessagesState, config, *, store: BaseStore):
        actor, thread = config["configurable"]["actor_id"], config["configurable"]["thread_id"]
        reply = llm.invoke(state["messages"])
        for message in (state["messages"][-1], reply):
            store.put((actor, thread), str(uuid.uuid4()), {"message": message})
        return {"messages": [reply]}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", agent)
    builder.add_edge(START, "agent")
    saver = AgentCoreMemorySaver(memory_id, region_name="cn-north-1", checkpoint_format=checkpoint_format,
                                 max_results=max_results)
    store = AgentCoreMemoryStore(memory_id=memory_id, region_name="cn-north-1")
    return builder.compile(checkpointer=saver, store=store), saver, store


@pytest.mark.parametrize("checkpoint_format", ["legacy", "snapshot"])
def test_saver_restores_thread_history_and_resumes(memory_id, checkpoint_format):
    config = {"configurable": {"thread_id": "t-" + uuid.uuid4().hex[:8], "actor_id": "alice"}}
    graph, _, _ = _graph(memory_id, ["hi Alice", "you said nuts"], checkpoint_format)
    graph.invoke({"messages": [HumanMessage("I am Alice, allergic to nuts")]}, config)
    first = graph.get_state(config).config["configurable"]["checkpoint_id"]
    graph.invoke({"messages": [HumanMessage("what did I say?")]}, config)

    # a fresh saver (new process) restores the thread; small pages exercise ListEvents pagination
    graph2, saver2, _ = _graph(memory_id, ["forked"], checkpoint_format, max_results=2)
    assert [m.content for m in graph2.get_state(config).values["messages"]] == [
        "I am Alice, allergic to nuts", "hi Alice", "what did I say?", "you said nuts"]
    history = list(graph2.get_state_history(config))
    assert len(history) >= 4 and history[0].config["configurable"]["checkpoint_id"] > first

    # another actor on the same thread id sees nothing
    other = {"configurable": {"thread_id": config["configurable"]["thread_id"], "actor_id": "bob"}}
    assert graph2.get_state(other).values == {}

    # resume (fork) from the first turn's checkpoint
    fork = {"configurable": {**config["configurable"], "checkpoint_id": first}}
    result = graph2.invoke({"messages": [HumanMessage("again")]}, fork)
    assert [m.content for m in result["messages"]] == ["I am Alice, allergic to nuts", "hi Alice", "again", "forked"]

    saver2.delete_thread(config["configurable"]["thread_id"], "alice")
    assert graph2.get_state(config).values == {}


def test_store_get_and_search(memory_id, agentcore_env):
    graph, _, store = _graph(memory_id, ["ok"])
    config = {"configurable": {"thread_id": "t-" + uuid.uuid4().hex[:8], "actor_id": "alice"}}
    graph.invoke({"messages": [HumanMessage("I drink oat milk latte")]}, config)

    store.put(("alice", "notes"), "k1", {"message": HumanMessage("first")})
    store.put(("alice", "notes"), "k1", {"message": HumanMessage("second")})
    assert store.get(("alice", "notes"), "k1").value["content"] == "second"   # last write wins
    assert store.get(("alice", "notes"), "missing") is None

    drain(agentcore_env["worker"])
    hits = store.search(("users", "alice"), query="oat milk latte", limit=5)
    assert any("oat milk" in h.value["content"] for h in hits)
    assert hits[0].value["namespaces"] == ["/users/alice/facts"]
    record = store.get(("users", "alice"), hits[0].key)            # memoryRecordId keys go to GetMemoryRecord
    assert record is not None and record.value["content"] == hits[0].value["content"]
    assert store.search(("users", "bob"), query="oat milk latte", limit=5) == []
