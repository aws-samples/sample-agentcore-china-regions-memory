"""Live probe for the summary and episodic (+ reflection) strategies (runs inside the VPC, like memory_expiry_probe.py).

Creates a memory with summaryMemoryStrategy and episodicMemoryStrategy (with reflection), writes two sessions of a
multi-turn conversation for one actor, waits for the worker to extract, then prints the records per namespace and
a RetrieveMemoryRecords result. Deletes the memory at the end. Uses only boto3 + the standard library.

    MEMORY_ENDPOINT=http://<internal-alb> AWS_REGION=cn-northwest-1 python memory_strategies_probe.py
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
ACTOR = "user-zhang"

SESSIONS = {
    "trip-session-1": [
        ("USER", "我下个月想去成都出差三天，顺便玩一天，帮我规划一下。"),
        ("ASSISTANT", "好的。出差三天建议住在高新区，方便去客户公司；多出的一天可以去宽窄巷子和大熊猫基地。需要我订酒店吗？"),
        ("USER", "酒店要离地铁近，预算每晚 600 以内，我不吃辣。"),
        ("ASSISTANT", "已为你筛选高新区地铁 1 号线附近、600 元以内的酒店；餐厅会优先推荐不辣的粤菜和江浙菜。"),
        ("USER", "就订第一家吧，另外帮我把回程改成周五晚上的航班。"),
        ("ASSISTANT", "已预订第一家酒店，回程改为周五 20:30 的航班，确认信息已发送到你的邮箱。"),
    ],
    "trip-session-2": [
        ("USER", "下周去杭州见客户，住一晚，还是老规矩。"),
        ("ASSISTANT", "按你之前的偏好：靠近地铁、每晚 600 以内、不吃辣。已为你找到滨江区地铁站旁的酒店，并推荐了附近的杭帮菜。"),
        ("USER", "可以，订吧。"),
        ("ASSISTANT", "已预订，入住信息已发送到你的邮箱。"),
    ],
}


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
    with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310  (scheme checked above)
        return json.loads(resp.read() or b"{}")


def records(mid: str, namespace: str) -> list[dict]:
    return call("POST", f"/memories/{mid}/memoryRecords", {"namespace": namespace, "maxResults": 50})["memoryRecordSummaries"]


def main() -> None:
    memory = call("POST", "/memories/create", {
        "name": "strategies_probe_" + uuid.uuid4().hex[:8],
        "eventExpiryDuration": 30,
        "memoryStrategies": [
            {"summaryMemoryStrategy": {"name": "summary", "namespaces": ["/summaries/{actorId}/{sessionId}"]}},
            {"episodicMemoryStrategy": {"name": "episodes", "namespaces": ["/episodes/{actorId}/{sessionId}"],
                                        "reflectionConfiguration": {"namespaces": ["/episodes/{actorId}"]}}},
        ],
    })["memory"]
    mid = memory["id"]
    print("memory", mid, [(s["type"], s["namespaces"]) for s in memory["strategies"]])
    try:
        base = time.time() - 600
        for i, (session, turns) in enumerate(SESSIONS.items()):
            for j, (role, text) in enumerate(turns):
                call("POST", f"/memories/{mid}/events", {
                    "actorId": ACTOR, "sessionId": session, "eventTimestamp": base + i * 300 + j,
                    "payload": [{"conversational": {"role": role, "content": {"text": text}}}]})
        namespaces = [f"/summaries/{ACTOR}/{s}" for s in SESSIONS] + [f"/episodes/{ACTOR}/{s}" for s in SESSIONS]
        deadline = time.time() + 240
        while time.time() < deadline and not all(records(mid, ns) for ns in namespaces):
            time.sleep(15)
        for ns in namespaces + [f"/episodes/{ACTOR}"]:
            print(f"\n== {ns}")
            for r in records(mid, ns):
                print(f"  [{r['memoryStrategyId']}] {r['namespaces']} :: {r['content']['text'][:400]}")
        reflections = [r for r in records(mid, f"/episodes/{ACTOR}") if r["namespaces"] == [f"/episodes/{ACTOR}"]]
        print(f"\n== reflection records (namespace exactly /episodes/{ACTOR}): {len(reflections)}")
        for r in reflections:
            print("  ", r["content"]["text"][:400])
        t0 = time.time()
        hits = call("POST", f"/memories/{mid}/retrieve", {
            "namespace": f"/episodes/{ACTOR}", "searchCriteria": {"searchQuery": "这个用户订酒店有什么习惯？", "topK": 3}})
        print(f"retrieve took {time.time() - t0:.1f}s")
        print("\n== retrieve /episodes/{actor} '这个用户订酒店有什么习惯？'")
        for r in hits["memoryRecordSummaries"]:
            print(f"  {round(r.get('score') or 0, 3)} {r['namespaces']} :: {r['content']['text'][:200]}")
        jobs = call("POST", f"/memories/{mid}/extractionJobs", {"maxResults": 20}).get("jobs", [])
        print("\njobs:", [(j.get("status"), j.get("failureReason")) for j in jobs])
        print("PROBE DONE")
    finally:
        call("DELETE", f"/memories/{mid}/delete")


if __name__ == "__main__":
    main()
