"""Model for the customer service agent.

This is the only file that differs between regions. Global regions: Bedrock through the default credential chain
(the Runtime execution role). China regions have no Bedrock: set MODEL_PROVIDER=openai and point MODEL_BASE_URL at an
OpenAI-compatible endpoint reachable from the VPC (e.g. a LiteLLM proxy); the API key is read from the Secrets
Manager secret MODEL_SECRET_NAME (key LLM_API_KEY), never from code.
"""

import json
import os

import boto3
from strands.models.bedrock import BedrockModel

MODEL_ID = os.getenv("MODEL_ID", "us.anthropic.claude-sonnet-5-5")


def load_model():
    if os.getenv("MODEL_PROVIDER", "bedrock") == "openai":
        from strands.models.openai import OpenAIModel

        secret = json.loads(boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["MODEL_SECRET_NAME"])["SecretString"])
        return OpenAIModel(client_args={"base_url": os.environ["MODEL_BASE_URL"], "api_key": secret["LLM_API_KEY"]},
                           model_id=MODEL_ID, params={"max_tokens": 2000})
    return BedrockModel(model_id=MODEL_ID, max_tokens=2000)
