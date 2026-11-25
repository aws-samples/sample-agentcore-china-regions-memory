"""A1: create (or reuse) the Memory with two long-term strategies and wait until ACTIVE."""

import json
import time

from bedrock_agentcore.memory import MemoryClient

from common import FACTS_NS, MEMORY_NAME, PREFERENCES_NS, PROFILE, REGION, STATE, session

client = MemoryClient(region_name=REGION, boto3_session=session())
start = time.time()
memory = client.create_or_get_memory(
    name=MEMORY_NAME,
    event_expiry_days=7,                                   # short-term events kept 7 days
    strategies=[
        {"userPreferenceMemoryStrategy": {"name": "preferences", "namespaces": [PREFERENCES_NS]}},
        {"semanticMemoryStrategy": {"name": "facts", "namespaces": [FACTS_NS]}},
    ],
)
mid = memory["id"]
while (status := client.get_memory_status(mid)) != "ACTIVE":
    print(f"  status={status} ({time.time() - start:.0f}s)")
    if status == "FAILED":
        raise SystemExit("memory creation failed")
    time.sleep(10)  # nosemgrep  (status polling interval)

STATE.write_text(json.dumps({"memoryId": mid}))
print(f"memory {mid} ACTIVE after {time.time() - start:.0f}s (profile={PROFILE}, region={REGION})")
for s in client.get_memory_strategies(mid):
    print(f"  strategy {s.get('type')}: {s.get('name')} -> {s.get('namespaces')}")
