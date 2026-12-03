"""Create (or reuse) a Memory with two long-term strategies for the LangGraph example and wait until ACTIVE.

    python create_memory.py            # prints the memory id; export it as MEMORY_ID for agent.py
"""

import os
import time

import boto3

REGION = os.environ.get("AWS_REGION", "cn-northwest-1")
NAME = os.environ.get("MEMORY_NAME", "langgraph_memory_demo")

control = boto3.client("bedrock-agentcore-control", region_name=REGION)
existing = [m["id"] for page in control.get_paginator("list_memories").paginate()
            for m in page["memories"] if m["id"].startswith(NAME + "-")]   # memory id = <name>-<suffix>
if existing:
    memory_id = existing[0]
else:
    memory_id = control.create_memory(
        name=NAME,
        eventExpiryDuration=7,
        memoryStrategies=[  # agent.py searches ("users", <actor>) -> namespacePath /users/<actor>: covers both
            {"semanticMemoryStrategy": {"name": "facts", "namespaces": ["/users/{actorId}/facts"]}},
            {"userPreferenceMemoryStrategy": {"name": "preferences", "namespaces": ["/users/{actorId}/preferences"]}},
        ],
    )["memory"]["id"]
while (status := control.get_memory(memoryId=memory_id)["memory"]["status"]) != "ACTIVE":
    if status == "FAILED":
        raise SystemExit("memory creation failed")
    time.sleep(5)  # nosemgrep  (status polling interval)
print(memory_id)
