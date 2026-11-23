"""Create (or reuse) the Memory used by the customer service agent, with the same four strategies the agentcore CLI
template declares for a long- and short-term memory project.

    python create_memory.py --region <region> [--name CsAgentMemory] [--expiry-days 30]

Prints the memory id: set it on the Runtime as MEMORY_CSAGENTMEMORY_ID. In China regions run it where the self-hosted
Memory service is reachable, with agentcore-cn installed and AGENTCORE_CN_MEMORY_ENDPOINT set.
"""

import argparse

from bedrock_agentcore.memory import MemoryClient

STRATEGIES = [
    {"semanticMemoryStrategy": {"name": "CsAgentMemory_Semantic", "namespaces": ["/users/{actorId}/facts"]}},
    {"userPreferenceMemoryStrategy": {"name": "CsAgentMemory_Userpreference", "namespaces": ["/users/{actorId}/preferences"]}},
    {"summaryMemoryStrategy": {"name": "CsAgentMemory_Summarization", "namespaces": ["/summaries/{actorId}/{sessionId}"]}},
    {"episodicMemoryStrategy": {"name": "CsAgentMemory_Episodic", "namespaces": ["/episodes/{actorId}/{sessionId}"],
                                "reflectionConfiguration": {"namespaces": ["/episodes/{actorId}"]}}},
]

p = argparse.ArgumentParser()
p.add_argument("--name", default="CsAgentMemory")
p.add_argument("--region", required=True)
p.add_argument("--expiry-days", type=int, default=30)
args = p.parse_args()
memory = MemoryClient(region_name=args.region).create_or_get_memory(
    name=args.name, strategies=STRATEGIES, event_expiry_days=args.expiry_days)
print(memory["id"])
