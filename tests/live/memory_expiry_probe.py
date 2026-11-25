"""Live probe for eventExpiryDuration (runs inside the VPC, e.g. as a one-off ECS task with the memory image).

Creates a memory with a 3-day expiry, writes one event dated 5 days ago and one dated now, and checks that
ListEvents only returns the recent one. The worker's housekeeping then deletes the expired row physically
(look for "housekeeping deleted N expired events" in the worker logs). Uses only boto3 + the standard library.

    MEMORY_ENDPOINT=http://<internal-alb> AWS_REGION=cn-northwest-1 python memory_expiry_probe.py
"""

import base64
import json
import os
import time
import urllib.request
import uuid

import boto3
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest

ENDPOINT = os.environ["MEMORY_ENDPOINT"].rstrip("/")
REGION = os.environ["AWS_REGION"]


def identity_header() -> str:
    """Same header agentcore-cn sends: a presigned STS GetCallerIdentity URL."""
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    suffix = "amazonaws.com.cn" if REGION.startswith("cn-") else "amazonaws.com"
    req = AWSRequest(method="GET", url=f"https://sts.{REGION}.{suffix}/?Action=GetCallerIdentity&Version=2011-06-15")
    SigV4QueryAuth(creds, "sts", REGION, expires=900).add_auth(req)
    return base64.b64encode(json.dumps({"url": req.url, "headers": {}}).encode()).decode()


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(ENDPOINT + path, method=method, data=json.dumps(body or {}).encode(),
                                 headers={"Content-Type": "application/json", "X-AgentCore-CN-Identity": identity_header()})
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
