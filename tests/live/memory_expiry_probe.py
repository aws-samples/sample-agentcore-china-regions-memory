"""Live probe for eventExpiryDuration (runs inside the VPC, e.g. as a one-off ECS task with the memory image).

Creates a memory with a 3-day expiry, writes one event dated 5 days ago and one dated now, and checks that
ListEvents only returns the recent one. The worker's housekeeping then deletes the expired row physically
(look for "housekeeping deleted N expired events" in the worker logs). Uses only boto3 + the standard library.

    MEMORY_ENDPOINT=<MemoryEndpoint> AWS_REGION=cn-northwest-1 python memory_expiry_probe.py
"""

import json
import os
import time
import urllib.request
import uuid

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

ENDPOINT = os.environ["MEMORY_ENDPOINT"].rstrip("/")
REGION = os.environ["AWS_REGION"]


def call(method: str, path: str, body: dict | None = None) -> dict:
    """Signed like agentcore-cn does: SigV4 for execute-api (private API Gateway with AWS_IAM authorization)."""
    data = json.dumps(body or {}).encode()
    signed = AWSRequest(method=method, url=ENDPOINT + path, data=data, headers={"Content-Type": "application/json"})
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), "execute-api", REGION).add_auth(signed)
    req = urllib.request.Request(signed.url, method=method, data=data, headers=dict(signed.headers.items()))
    if not req.full_url.startswith(("http://", "https://")):
        raise ValueError(f"unsupported URL scheme: {req.full_url}")
    with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310  (scheme checked above)
        return json.loads(resp.read() or b"{}")


def event(text: str, ts: float) -> dict:
    return {"actorId": "probe", "sessionId": "probe-session", "eventTimestamp": ts,
            "payload": [{"conversational": {"role": "USER", "content": {"text": text}}}], "extractionMode": "SKIP"}


def main() -> None:
    memory = call("POST", "/memories/create", {"name": "expiry_probe_" + uuid.uuid4().hex[:8], "eventExpiryDuration": 3})["memory"]
    mid = memory["id"]
    now = time.time()
    call("POST", f"/memories/{mid}/events", event("old event", now - 5 * 86400))
    call("POST", f"/memories/{mid}/events", event("new event", now))
    events = call("POST", f"/memories/{mid}/actor/probe/sessions/probe-session", {"includePayloads": True})["events"]
    texts = [e["payload"][0]["conversational"]["content"]["text"] for e in events]
    print(json.dumps({"memoryId": mid, "eventExpiryDuration": memory["eventExpiryDuration"], "visibleEvents": texts}))
    assert texts == ["new event"], texts
    print("PROBE OK: expired event hidden; worker housekeeping will delete it physically")


if __name__ == "__main__":
    main()
