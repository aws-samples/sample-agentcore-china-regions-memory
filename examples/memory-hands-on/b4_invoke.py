"""Call the deployed Runtime with boto3 (what a backend does in production).

    RUNTIME_ARN=arn:<partition>:bedrock-agentcore:<region>:<account-id>:runtime/<id> DEMO_REGION=<region> \
    python b4_invoke.py --actor alice --session alice-session-0002-bbbbbbbbbbbbbbbbbbbb "我有个耳机想退款"

Prints the assistant text: from a streaming (SSE) agent such as examples/memory-cs-agent or the agentcore CLI
template, or from a JSON agent ({"answer": ...}). The answer can contain recalled end-user data (synthetic in
this demo): do not send this output to shared logs.
"""

import argparse
import json
import os

from common import session


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--actor", required=True, help="end-user id -> Memory actorId (set from a verified identity)")
    p.add_argument("--session", required=True, help="runtimeSessionId, at least 33 characters")
    p.add_argument("prompt", nargs="+")
    args = p.parse_args()
    if len(args.session) < 33:
        raise SystemExit("--session must be at least 33 characters")

    resp = session().client("bedrock-agentcore").invoke_agent_runtime(
        agentRuntimeArn=os.environ["RUNTIME_ARN"],
        runtimeSessionId=args.session,
        contentType="application/json",
        payload=json.dumps({"prompt": " ".join(args.prompt), "actor_id": args.actor}).encode(),
    )
    if "text/event-stream" not in resp.get("contentType", ""):     # non-streaming (JSON) agent
        body = json.loads(resp["response"].read())
        print(body.get("answer", body) if isinstance(body, dict) else body)
        return
    text = []
    for line in resp["response"].iter_lines():
        line = line.decode("utf-8")
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:]).get("event", {})
        except (ValueError, AttributeError):
            continue
        delta = event.get("contentBlockDelta", {}).get("delta", {})
        if "text" in delta:
            text.append(delta["text"])
    print("".join(text).strip())


if __name__ == "__main__":
    main()
