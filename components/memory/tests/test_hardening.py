"""Audit log line, topK bound and required model settings."""
import logging

import boto3
import pytest
from botocore.exceptions import ClientError

from agentcore_cn_memory.config import Settings


def test_model_settings_are_required(monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_MODEL", "EMBEDDING_BASE_URL", "EMBEDDING_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert set(Settings().missing_model_settings()) == {
        "LLM_BASE_URL", "LLM_MODEL", "EMBEDDING_BASE_URL (or LLM_BASE_URL)", "EMBEDDING_MODEL"}
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "chat")
    monkeypatch.setenv("EMBEDDING_MODEL", "embed")
    assert Settings().missing_model_settings() == []


def test_audit_line_and_top_k_bound(agentcore_env, caplog):
    control = boto3.client("bedrock-agentcore-control", region_name="cn-north-1")
    data = boto3.client("bedrock-agentcore", region_name="cn-north-1")
    memory_id = control.create_memory(name="hardening_check", eventExpiryDuration=7)["memory"]["id"]
    try:
        with caplog.at_level(logging.INFO, logger="agentcore_cn_memory.audit"):
            data.list_actors(memoryId=memory_id)
            with pytest.raises(ClientError) as err:
                data.retrieve_memory_records(memoryId=memory_id, namespace="/", searchCriteria={"searchQuery": "x", "topK": 101})
        assert err.value.response["Error"]["Code"] == "ValidationException"
        lines = [r.getMessage() for r in caplog.records if r.name == "agentcore_cn_memory.audit"]
        assert any(f"operation=list_actors memory={memory_id} status=200" in line and "caller=arn:aws-cn:sts::" in line
                   for line in lines)
        assert any("operation=retrieve_records" in line and "status=400" in line for line in lines)
        assert not any("X-AgentCore-CN-Identity" in line or "Signature" in line for line in lines)
    finally:
        control.delete_memory(memoryId=memory_id)
