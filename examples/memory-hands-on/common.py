"""Shared settings for the AgentCore Memory hands-on (the same scripts run in global regions and in China regions).

Region and credentials:
    DEMO_REGION        region of the Memory resource (default us-east-1; cn-northwest-1 / cn-north-1 in China).
                       Deliberately not AWS_REGION, which tools often set for their own purposes.
    AWS_PROFILE        optional; unset on an EC2 host / container to use its role.

China regions additionally need (see docs/guidance.html):
    pip install <repo>/sdk (agentcore-cn, not on PyPI)  and  AGENTCORE_CN_MEMORY_ENDPOINT=<MemoryEndpoint>   (Memory calls -> self-hosted service)

Model (China regions have no Bedrock):
    MODEL_PROVIDER     bedrock (default) | openai
    MODEL_ID           default us.anthropic.claude-sonnet-5-5
    bedrock:  BEDROCK_REGION (default us-east-1 in China, DEMO_REGION elsewhere). Credentials always come from the
              default chain (profile / instance role); no keys are passed in code. From a China region, global Bedrock
              is only reachable with a short-term Bedrock API key in AWS_BEARER_TOKEN_BEDROCK (boto3 picks it up).
    openai:   MODEL_BASE_URL + MODEL_API_KEY (or LLM_API_KEY in the Secrets Manager secret MODEL_SECRET_NAME);
              the usual choice in China regions (e.g. DeepSeek / Qwen)
"""

import json
import os
from pathlib import Path

import boto3

PROFILE = os.getenv("AWS_PROFILE") or None
REGION = os.getenv("DEMO_REGION", "us-east-1")
MEMORY_NAME = os.getenv("MEMORY_NAME", "cs_agent_memory_demo")
MODEL_ID = os.getenv("MODEL_ID", "us.anthropic.claude-sonnet-5-5")
IN_CHINA = REGION.startswith("cn-")

# Namespaces written by the strategies (a1) and read by the agent (a2): the two sides must agree.
PREFERENCES_NS = "/users/{actorId}/preferences"
FACTS_NS = "/users/{actorId}/facts"

SYSTEM_PROMPT = """You are a customer service agent for an online electronics store.
Be helpful, professional, and concise. Use the available tools to look up customer
information and process requests.

Important guidelines:
- Always ask for the customer ID first if you don't have it (unless it is already known from context).
- Use tool data to answer questions, don't ask for info you already have.
- Follow the user's known preferences (language, format) if provided."""

STATE = Path(__file__).with_name(".memory.json")   # a1 writes the memory id here


def session() -> boto3.Session:
    return boto3.Session(profile_name=PROFILE, region_name=REGION)


def memory_id() -> str:
    if os.getenv("MEMORY_ID"):
        return os.environ["MEMORY_ID"]
    if not STATE.exists():
        raise SystemExit("No memory yet: run `python a1_create_memory.py` first (or set MEMORY_ID).")
    return json.loads(STATE.read_text())["memoryId"]


def _secret() -> dict:
    name = os.getenv("MODEL_SECRET_NAME")
    if not name:
        return {}
    return json.loads(session().client("secretsmanager").get_secret_value(SecretId=name)["SecretString"])


def build_model():
    """Strands model for the demo agent (Bedrock, or any OpenAI-compatible endpoint)."""
    if os.getenv("MODEL_PROVIDER", "bedrock") == "openai":
        from strands.models.openai import OpenAIModel

        key = os.getenv("MODEL_API_KEY") or _secret().get("LLM_API_KEY")
        return OpenAIModel(client_args={"base_url": os.environ["MODEL_BASE_URL"], "api_key": key}, model_id=MODEL_ID)
    from strands.models import BedrockModel

    region = os.getenv("BEDROCK_REGION", "us-east-1" if IN_CHINA else REGION)
    return BedrockModel(model_id=MODEL_ID, boto_session=boto3.Session(profile_name=PROFILE, region_name=region))
