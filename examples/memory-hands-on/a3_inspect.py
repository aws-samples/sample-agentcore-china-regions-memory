"""A3: look at what is stored, with plain boto3 calls (what the SDKs do under the hood).

    python a3_inspect.py events  --actor alice --session demo-session-001   # short-term: raw events
    python a3_inspect.py records --actor alice                              # long-term: extracted records
    python a3_inspect.py wait    --actor alice                              # poll until records appear, report latency
    python a3_inspect.py search  --actor alice "退款"                        # semantic retrieval
"""

import argparse
import json
import time

from common import FACTS_NS, PREFERENCES_NS, memory_id, session

dp = session().client("bedrock-agentcore")   # data plane


def namespaces(actor: str) -> list[str]:
    return [ns.format(actorId=actor) for ns in (PREFERENCES_NS, FACTS_NS)]


def readable(text: str) -> str:
    """Strands stores each message as JSON text ({"message": {"role", "content": [...]}}); show its blocks."""
    try:
        blocks = json.loads(text)["message"]["content"]
    except (ValueError, KeyError, TypeError):
        return text[:120]
    parts = []
    for b in blocks:
        if "text" in b:
            parts.append(b["text"].replace("\n", " ")[:100])
        elif "toolUse" in b:
            parts.append(f"[toolUse {b['toolUse']['name']}({json.dumps(b['toolUse'].get('input'), ensure_ascii=False)})]")
        elif "toolResult" in b:
            parts.append("[toolResult]")
    return " ".join(parts)


def events(args) -> None:
    resp = dp.list_events(memoryId=memory_id(), actorId=args.actor, sessionId=args.session,
                          includePayloads=True, maxResults=50)
    for ev in sorted(resp["events"], key=lambda e: e["eventTimestamp"]):
        for item in ev.get("payload", []):
            if "conversational" in item:
                c = item["conversational"]
                print(f"{ev['eventTimestamp']:%H:%M:%S} {c['role']:<9} {readable(c['content']['text'])}")
            else:
                state = (ev.get("metadata") or {}).get("stateType", {}).get("stringValue", "?")
                print(f"{ev['eventTimestamp']:%H:%M:%S} {next(iter(item)):<9} (state snapshot: {state})")
    print(f"-- {len(resp['events'])} event(s)")


def list_records(actor: str) -> list[dict]:
    out = []
    for ns in namespaces(actor):
        out += [(ns, r) for r in dp.list_memory_records(memoryId=memory_id(), namespace=ns,
                                                        maxResults=50)["memoryRecordSummaries"]]
    return out


def records(args) -> None:
    rows = list_records(args.actor)
    for ns, r in rows:
        print(f"{ns:<28} {r['createdAt']:%H:%M:%S} {r['content']['text']}")
    print(f"-- {len(rows)} record(s)")


def wait(args) -> None:
    start = time.time()
    while not (rows := list_records(args.actor)):
        print(f"  no long-term records yet ({time.time() - start:.0f}s)")
        time.sleep(15)  # nosemgrep  (polling for asynchronous extraction)
    print(f"{len(rows)} record(s) after {time.time() - start:.0f}s of polling:")
    for ns, r in rows:
        print(f"  {ns}: {r['content']['text']}")


def search(args) -> None:
    for ns in namespaces(args.actor):
        resp = dp.retrieve_memory_records(memoryId=memory_id(), namespace=ns,
                                          searchCriteria={"searchQuery": " ".join(args.query), "topK": 5})
        for r in resp["memoryRecordSummaries"]:
            print(f"{ns:<28} score={r.get('score', 0):.2f} {r['content']['text']}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["events", "records", "wait", "search"])
    p.add_argument("--actor", default="alice")
    p.add_argument("--session", default="demo-session-001")
    p.add_argument("query", nargs="*")
    args = p.parse_args()
    {"events": events, "records": records, "wait": wait, "search": search}[args.cmd](args)


if __name__ == "__main__":
    main()
