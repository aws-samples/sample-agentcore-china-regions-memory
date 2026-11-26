"""A2/A4/A5: chat with a Strands customer service agent backed by AgentCore Memory.

    python a2_chat.py --actor alice --session demo-session-001 "我是客户 C-1001，以后请用中文、要点式简短回复"
    python a2_chat.py --actor alice --session demo-session-001            # interactive (empty line to quit)

Prints, for every turn, how many long-term records the session manager injected; add --show-memory to print
the injected <user_context> block itself. That block and the agent's answers contain end-user data (synthetic in
this demo): do not send this output to shared logs.
"""

import argparse
import logging

from bedrock_agentcore.memory.integrations.strands.config import AgentCoreMemoryConfig, RetrievalConfig
from bedrock_agentcore.memory.integrations.strands.session_manager import AgentCoreMemorySessionManager
from strands import Agent

from common import FACTS_NS, PREFERENCES_NS, REGION, SYSTEM_PROMPT, build_model, memory_id, session
from customer_service_tools import get_order_history, lookup_customer, process_refund

logging.basicConfig(level=logging.WARNING)


def build_agent(actor: str, session_id: str) -> Agent:
    config = AgentCoreMemoryConfig(
        memory_id=memory_id(), actor_id=actor, session_id=session_id,
        retrieval_config={                                   # long-term namespaces searched before each model call
            PREFERENCES_NS: RetrievalConfig(top_k=5, relevance_score=0.2),
            FACTS_NS: RetrievalConfig(top_k=5, relevance_score=0.2),
        },
    )
    sm = AgentCoreMemorySessionManager(config, region_name=REGION, boto_session=session())
    return Agent(
        model=build_model(),
        tools=[lookup_customer, get_order_history, process_refund],
        system_prompt=SYSTEM_PROMPT,
        session_manager=sm,
        callback_handler=None,
    )


def injected_context(agent: Agent) -> str | None:
    """The <user_context> block the session manager prepended to the latest user message, if any."""
    # Tool results also come back as role=user messages, so skip those and stop at the latest real prompt.
    for msg in reversed(agent.messages):
        texts = [b["text"] for b in msg.get("content", []) if "text" in b]
        if msg.get("role") == "user" and texts:
            return next((t for t in texts if "<user_context>" in t), None)
    return None


def turn(agent: Agent, prompt: str, show_memory: bool) -> None:
    result = agent(prompt)
    ctx = injected_context(agent)
    if show_memory:
        print(f"\n[long-term memory injected] {ctx or '(none)'}")
    else:
        lines = [ln for ln in (ctx or "").splitlines() if ln.strip() and not ln.strip().startswith("<")]
        print(f"\n[long-term memory injected] {len(lines)} line(s); --show-memory prints them")
    print(f"\nuser: {prompt}\nagent: {str(result).strip()}\n")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--actor", default="alice")
    p.add_argument("--session", required=True, help="session id (any string; Runtime requires >= 33 chars)")
    p.add_argument("--show-memory", action="store_true", help="print the injected long-term memory (end-user data)")
    p.add_argument("prompt", nargs="*")
    args = p.parse_args()
    agent = build_agent(args.actor, args.session)
    print(f"restored {len(agent.messages)} message(s) from short-term memory for session {args.session}")
    if args.prompt:
        turn(agent, " ".join(args.prompt), args.show_memory)
        return
    while prompt := input("you> ").strip():
        turn(agent, prompt, args.show_memory)


if __name__ == "__main__":
    main()
