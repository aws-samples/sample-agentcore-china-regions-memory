"""A LangGraph agent with AgentCore Memory: AgentCoreMemorySaver (short-term) + AgentCoreMemoryStore (long-term).

    python agent.py chat    --actor alice --thread t1 "我叫 Alice，对坚果过敏，回复请用中文要点"
    python agent.py history --actor alice --thread t1                  # checkpoints of the thread, newest first
    python agent.py chat    --actor alice --thread t1 --checkpoint <id> "..."   # continue from an earlier checkpoint
    python agent.py recall  --actor alice "饮食" --show-memory            # long-term records of the actor
    python agent.py forget  --actor alice --thread t1                  # delete every event of (actor, thread)

Environment: AWS_REGION, MEMORY_ID, MODEL_BASE_URL, MODEL_ID, and MODEL_SECRET_NAME (Secrets Manager secret whose
JSON key LLM_API_KEY holds the model API key). In China regions also install agentcore-cn (../../sdk) and set
AGENTCORE_CN_MEMORY_ENDPOINT.

Output may contain end-user data (synthetic in this demo): `chat` prints the agent's reply, which can draw on recalled
memory. `recall` and `history` print only metadata (scores, namespaces, checkpoint ids, counts) unless --show-memory
is given. Keep the output out of shared logs.
"""

import argparse
import json
import os
import uuid

import boto3
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.store.base import BaseStore
from langgraph_checkpoint_aws import AgentCoreMemorySaver, AgentCoreMemoryStore

REGION = os.environ.get("AWS_REGION", "cn-northwest-1")
MEMORY_ID = os.environ["MEMORY_ID"]  # output of create_memory.py
SYSTEM = "你是一个简洁的助手。已知的用户长期记忆：\n{memories}"


def build_llm() -> ChatOpenAI:
    secret = boto3.client("secretsmanager", region_name=REGION).get_secret_value(SecretId=os.environ["MODEL_SECRET_NAME"])
    key = json.loads(secret["SecretString"])["LLM_API_KEY"]
    return ChatOpenAI(base_url=os.environ["MODEL_BASE_URL"], model=os.environ["MODEL_ID"], api_key=key)


def build_graph(llm=None):
    def call_model(state: MessagesState, config, *, store: BaseStore):
        actor, thread = config["configurable"]["actor_id"], config["configurable"]["thread_id"]
        question = state["messages"][-1]
        # Long-term memory: search every namespace under /users/<actor> (facts and preferences).
        hits = store.search(("users", actor), query=question.text, limit=5)
        memories = "\n".join(f"- {h.value['content']}" for h in hits) or "（无）"
        reply = (llm or build_llm()).invoke([SystemMessage(SYSTEM.format(memories=memories)), *state["messages"]])
        # Write the turn as conversational events; the Memory strategies extract facts / preferences from them.
        for message in (question, reply):
            store.put((actor, thread), str(uuid.uuid4()), {"message": message})
        return {"messages": [reply]}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", call_model)
    builder.add_edge(START, "agent")
    saver = AgentCoreMemorySaver(MEMORY_ID, region_name=REGION)
    store = AgentCoreMemoryStore(memory_id=MEMORY_ID, region_name=REGION)
    return builder.compile(checkpointer=saver, store=store), saver, store


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["chat", "history", "recall", "forget"])
    parser.add_argument("text", nargs="?")
    parser.add_argument("--actor", required=True)
    parser.add_argument("--thread")
    parser.add_argument("--checkpoint", help="chat: continue from this checkpoint instead of the latest one")
    parser.add_argument("--show-memory", action="store_true",
                        help="recall / history: also print record content and message text (end-user data)")
    args = parser.parse_args()

    graph, saver, store = build_graph()
    config = {"configurable": {"thread_id": args.thread, "actor_id": args.actor}}
    if args.command == "chat":
        if args.checkpoint:
            config["configurable"]["checkpoint_id"] = args.checkpoint
        result = graph.invoke({"messages": [HumanMessage(args.text)]}, config)
        print(f"[{len(result['messages'])} messages in thread]\nuser: {args.text}\nagent: {result['messages'][-1].text}")
    elif args.command == "history":
        for snap in graph.get_state_history(config):
            messages = snap.values.get("messages", [])
            line = [snap.config["configurable"]["checkpoint_id"], f"step={snap.metadata.get('step')}", f"messages={len(messages)}"]
            if args.show_memory and messages:
                line.append(repr(messages[-1].text[:40]))
            print(*line)
    elif args.command == "recall":
        hits = store.search(("users", args.actor), query=args.text, limit=10)
        for hit in hits:
            print(f"{hit.score or 0:.2f}  {hit.value['namespaces']}" + (f"  {hit.value['content']}" if args.show_memory else ""))
        print(f"{len(hits)} records" + ("" if args.show_memory else " (add --show-memory to print their content)"))
    elif args.command == "forget":
        saver.delete_thread(args.thread, args.actor)
        print(f"deleted thread {args.thread} of {args.actor}")


if __name__ == "__main__":
    main()
