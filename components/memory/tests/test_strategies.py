import pytest

from agentcore_cn_memory import strategies as strat
from agentcore_cn_memory.errors import ValidationException


def test_builtin_defaults():
    s = strat.normalize("summaryMemoryStrategy", {"name": "sum"})
    assert s["type"] == "SUMMARIZATION" and s["strategyId"].startswith("sum-")
    assert s["namespaces"] == s["namespaceTemplates"] == ["/strategies/{memoryStrategyId}/actors/{actorId}/sessions/{sessionId}/"]


def test_custom_override_shape_and_prompt():
    s = strat.normalize("customMemoryStrategy", {"name": "c", "configuration": {"userPreferenceOverride": {
        "extraction": {"appendToPrompt": "only food", "modelId": "m"}}}})
    assert s["type"] == "CUSTOM" and strat.effective_type(s) == "USER_PREFERENCE"
    assert strat.appended_prompt(s, "extraction") == "only food"
    assert strat.appended_prompt(s, "consolidation") == ""


def test_episodic_reflection_namespaces():
    s = strat.normalize("episodicMemoryStrategy", {"name": "ep", "reflectionConfiguration": {"namespaces": ["/r/{actorId}/"]}})
    assert strat.reflection_namespaces(s) == ["/r/{actorId}/"]


def test_resolve_namespace_keeps_unknown_variables():
    assert strat.resolve_namespace("/s/{memoryStrategyId}/a/{actorId}/{tenant}/", {"memoryStrategyId": "x", "actorId": "u"}) == "/s/x/a/u/{tenant}/"


def test_invalid():
    with pytest.raises(ValidationException):
        strat.normalize("semanticMemoryStrategy", {"name": "bad name"})
    with pytest.raises(ValidationException):
        strat.normalize("customMemoryStrategy", {"name": "c", "configuration": {}})


def test_strands_session_messages_are_unwrapped():
    import json

    from agentcore_cn_memory.worker import _messages

    turn = json.dumps({"message": {"role": "user", "content": [{"text": "我喜欢喝美式咖啡"}]}, "message_id": 0})
    tool_use = json.dumps({"message": {"role": "assistant", "content": [
        {"toolUse": {"toolUseId": "t1", "name": "lookup_customer", "input": {"customer_id": "C-1001"}}}]}})
    tool_result = json.dumps({"message": {"role": "user", "content": [
        {"toolResult": {"toolUseId": "t1", "status": "success", "content": [{"text": "Customer: Sarah Johnson"}]}}]}})
    empty = json.dumps({"message": {"role": "assistant", "content": [{"reasoningContent": {}}]}})
    events = [{"payload": [{"conversational": {"role": "USER", "content": {"text": turn}}},
                           {"conversational": {"role": "ASSISTANT", "content": {"text": tool_use}}},
                           {"conversational": {"role": "USER", "content": {"text": tool_result}}},
                           {"conversational": {"role": "ASSISTANT", "content": {"text": empty}}},
                           {"conversational": {"role": "ASSISTANT", "content": {"text": "plain text"}}}]}]
    # Tool calls and results are kept (native extracts facts from them, e.g. the customer profile).
    assert _messages(events) == [{"role": "user", "content": "我喜欢喝美式咖啡"},
                                 {"role": "assistant", "content": '[tool call] lookup_customer({"customer_id": "C-1001"})'},
                                 {"role": "user", "content": "[tool result] Customer: Sarah Johnson"},
                                 {"role": "assistant", "content": "plain text"}]


def test_long_tool_results_are_clipped():
    import json

    from agentcore_cn_memory.worker import _TOOL_TEXT_LIMIT, _unwrap

    text = json.dumps({"message": {"role": "user", "content": [
        {"toolResult": {"toolUseId": "t", "content": [{"text": "x" * (_TOOL_TEXT_LIMIT * 2)}]}}]}})
    assert len(_unwrap(text)) < _TOOL_TEXT_LIMIT + 50


def test_actor_scopes_follow_custom_episode_namespaces():
    v = {"actorId": "alice", "sessionId": "s1", "memoryStrategyId": "ep-1"}
    assert strat.actor_scopes(["/episodes/{actorId}/{sessionId}"], v) == ["/episodes/alice/"]
    assert strat.actor_scopes([], v) == ["/strategies/ep-1/actors/alice/sessions/"]
    assert strat.actor_scopes(["/episodes/{actorId}"], v) == ["/episodes/alice"]
