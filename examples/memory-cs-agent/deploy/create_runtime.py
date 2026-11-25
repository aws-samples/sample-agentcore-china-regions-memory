"""Create the VPC-mode AgentCore Runtime for the customer service agent and wait until READY.

    python create_runtime.py --region cn-northwest-1 --image <ecr-uri>:<tag> --role-arn <role-arn> \
        --subnets <private-subnet-1> <private-subnet-2> --security-group <runtime-sg> \
        --env AGENTCORE_CN_MEMORY_ENDPOINT=<MemoryEndpoint> --env MEMORY_CSAGENTMEMORY_ID=<memory-id> \
        --env MODEL_PROVIDER=openai --env MODEL_BASE_URL=<model-endpoint> --env MODEL_ID=<chat-model> \
        --env MODEL_SECRET_NAME=<secret-name>

CreateAgentRuntime reports an invalid --role-arn as AccessDeniedException ("not authorized to perform:
bedrock-agentcore:CreateAgentRuntime"), not as a validation error, so check the role ARN first when you see it.
"""

import argparse
import time

import boto3
from botocore.config import Config

POLL_SECONDS = 15

p = argparse.ArgumentParser()
p.add_argument("--region", required=True)
p.add_argument("--name", default="memory_cs_agent")
p.add_argument("--image", required=True)
p.add_argument("--role-arn", required=True)
p.add_argument("--subnets", nargs="+", required=True)
p.add_argument("--security-group", required=True)
p.add_argument("--env", action="append", default=[], help="KEY=VALUE, repeatable")
args = p.parse_args()

control = boto3.client("bedrock-agentcore-control", region_name=args.region,
                       config=Config(retries={"max_attempts": 10, "mode": "standard"}))   # ride out transient network errors
runtime = control.create_agent_runtime(
    agentRuntimeName=args.name,
    agentRuntimeArtifact={"containerConfiguration": {"containerUri": args.image}},
    roleArn=args.role_arn,
    networkConfiguration={"networkMode": "VPC",
                          "networkModeConfig": {"subnets": args.subnets, "securityGroups": [args.security_group]}},
    environmentVariables=dict(kv.split("=", 1) for kv in args.env),
)
print("created", runtime["agentRuntimeId"])
deadline = time.monotonic() + 30 * 60
while (status := control.get_agent_runtime(agentRuntimeId=runtime["agentRuntimeId"])["status"]) not in ("READY", "CREATE_FAILED"):
    if time.monotonic() > deadline:
        raise SystemExit(f"Runtime still {status} after 30 minutes")
    time.sleep(POLL_SECONDS)  # nosemgrep  (status polling interval)
print(status, runtime["agentRuntimeArn"])
