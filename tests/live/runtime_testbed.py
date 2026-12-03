"""Live testbed: deploy an agent image (e.g. examples/memory-cs-agent) to (China) AgentCore Runtime in VPC mode and invoke it.

    python runtime_testbed.py setup --image <ecr uri> --memory-endpoint <MemoryEndpoint> [--env K=V ...]
    python runtime_testbed.py invoke --prompt "..." [--session S] [--actor A] [--raw]
    python runtime_testbed.py update-env --env K=V ...
    python runtime_testbed.py teardown
Uses the private subnets of the <STACK_PREFIX>-foundation VPC (env STACK_PREFIX, default agentcore-cn); the Runtime role may
read the secret MODEL_SECRET_NAME (default agentcore-cn/model). State is kept in .runtime.json next to this file.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from pathlib import Path

import boto3

PREFIX = "agentcore-cn-test"
STACK_PREFIX = os.environ.get("STACK_PREFIX", "agentcore-cn")          # CDK prefix of the deployed stacks
MODEL_SECRET = os.environ.get("MODEL_SECRET_NAME", "agentcore-cn/model")  # secret the agent reads
STATE = Path(__file__).with_name(os.environ.get("RUNTIME_STATE", ".runtime.json"))


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=2))


def memory_api_arn(s: boto3.Session) -> str:
    """ARN of the Memory REST API: output MemoryApiArn of the <STACK_PREFIX>-memory stack."""
    outputs = s.client("cloudformation").describe_stacks(StackName=f"{STACK_PREFIX}-memory")["Stacks"][0]["Outputs"]
    value = next(o["OutputValue"] for o in outputs if o["OutputKey"] == "MemoryApiArn")
    return value


def setup(args, s: boto3.Session):
    iam, ec2, ctl = s.client("iam"), s.client("ec2"), s.client("bedrock-agentcore-control")
    account = s.client("sts").get_caller_identity()["Account"]
    region, partition = s.region_name, "aws-cn" if s.region_name.startswith("cn-") else "aws"
    state = load()

    vpc_id = ec2.describe_vpcs(Filters=[{"Name": "tag:aws:cloudformation:stack-name", "Values": [f"{STACK_PREFIX}-foundation"]}])["Vpcs"][0]["VpcId"]
    subnets = [x["SubnetId"] for x in ec2.describe_subnets(Filters=[
        {"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "tag:aws-cdk:subnet-type", "Values": ["Private"]}])["Subnets"]]
    try:
        sg = ec2.create_security_group(GroupName=f"{PREFIX}-runtime", Description="agentcore-cn runtime test", VpcId=vpc_id)["GroupId"]
    except ec2.exceptions.ClientError:
        sg = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [f"{PREFIX}-runtime"]},
                                                   {"Name": "vpc-id", "Values": [vpc_id]}])["SecurityGroups"][0]["GroupId"]

    runtime_name = os.environ.get("RUNTIME_NAME", f"{PREFIX.replace('-', '_')}_memory_agent")
    role_name = f"{PREFIX}-runtime"
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                                                     "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": account}}}]}
    try:
        role_arn = iam.create_role(RoleName=role_name, AssumeRolePolicyDocument=json.dumps(trust))["Role"]["Arn"]
    except iam.exceptions.EntityAlreadyExistsException:
        role_arn = iam.get_role(RoleName=role_name)["Role"]["Arn"]
    arn = lambda svc, res: f"arn:{partition}:{svc}:{region}:{account}:{res}"  # noqa: E731
    iam.put_role_policy(RoleName=role_name, PolicyName="inline", PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], "Resource": arn("ecr", "repository/*")},
        {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
        # Least privilege: write only to the AgentCore Runtime log groups; listing log groups needs "*" by API design.
        {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:DescribeLogStreams"],
         "Resource": arn("logs", "log-group:/aws/bedrock-agentcore/runtimes/*")},
        {"Effect": "Allow", "Action": "logs:DescribeLogGroups", "Resource": arn("logs", "log-group:*")},
        {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": arn("logs", "log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*")},
        {"Effect": "Allow", "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules",
                                       "xray:GetSamplingTargets"], "Resource": "*"},
        {"Effect": "Allow", "Action": "cloudwatch:PutMetricData", "Resource": "*",
         "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}},
        {"Effect": "Allow", "Action": ["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                                       "bedrock-agentcore:GetWorkloadAccessTokenForUserId"],
         "Resource": [arn("bedrock-agentcore", "workload-identity-directory/default"),
                      arn("bedrock-agentcore", f"workload-identity-directory/default/workload-identity/{runtime_name}-*")]},
        {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": arn("secretsmanager", f"secret:{MODEL_SECRET}-*")},
        # Memory API: private API Gateway with AWS_IAM authorization (stack output MemoryApiArn).
        {"Effect": "Allow", "Action": "execute-api:Invoke", "Resource": f"{memory_api_arn(s)}/prod/*/*"},
    ]}))
    time.sleep(10)

    env = dict(kv.split("=", 1) for kv in args.env or [])
    env["AGENTCORE_CN_MEMORY_ENDPOINT"] = args.memory_endpoint
    rt = ctl.create_agent_runtime(
        agentRuntimeName=runtime_name,
        agentRuntimeArtifact={"containerConfiguration": {"containerUri": args.image}},
        roleArn=role_arn,
        networkConfiguration={"networkMode": "VPC", "networkModeConfig": {"subnets": subnets, "securityGroups": [sg]}},
        environmentVariables=env,
    )
    state.update(runtimeId=rt["agentRuntimeId"], runtimeArn=rt["agentRuntimeArn"], roleName=role_name, securityGroup=sg)
    save(state)
    for _ in range(120):
        status = ctl.get_agent_runtime(agentRuntimeId=rt["agentRuntimeId"])["status"]
        if status == "READY":
            break
        if status.endswith("FAILED"):
            raise RuntimeError(ctl.get_agent_runtime(agentRuntimeId=rt["agentRuntimeId"]).get("failureReason", status))
        time.sleep(10)
    print(json.dumps(state, indent=2))


def update_env(args, s: boto3.Session):
    """Change environment variables of the test runtime (keeps image, role and network)."""
    ctl, state = s.client("bedrock-agentcore-control"), load()
    rt = ctl.get_agent_runtime(agentRuntimeId=state["runtimeId"])
    env = {**rt.get("environmentVariables", {}), **dict(kv.split("=", 1) for kv in args.env)}
    network = rt["networkConfiguration"]
    network.get("networkModeConfig", {}).pop("requireServiceS3Endpoint", None)  # read-only after creation
    ctl.update_agent_runtime(agentRuntimeId=state["runtimeId"], agentRuntimeArtifact=rt["agentRuntimeArtifact"],
                             roleArn=rt["roleArn"], networkConfiguration=network, environmentVariables=env)
    for _ in range(60):
        if ctl.get_agent_runtime(agentRuntimeId=state["runtimeId"])["status"] == "READY":
            break
        time.sleep(10)
    # Names only: values can hold endpoints or credentials and must not reach the console or shared logs.
    print("runtime environment variables:", ", ".join(sorted(env)))


def invoke(args, s: boto3.Session):
    state = load()
    session = args.session or state.setdefault("session", f"test-session-{uuid.uuid4().hex}")
    save(state)
    r = s.client("bedrock-agentcore").invoke_agent_runtime(
        agentRuntimeArn=state["runtimeArn"], runtimeSessionId=session,
        # Explicit content type and accept header; some agent frameworks answer 415 without them.
        contentType="application/json", accept="application/json",
        payload=json.dumps({"prompt": args.prompt, "actor_id": args.actor}).encode())
    body = r["response"].read().decode()
    # The response can contain recalled end-user data: print only the answer unless --raw is given,
    # and do not forward this output to shared logs.
    if args.raw:
        print(body)
        return
    print(answer_text(body) or f"<{len(body)} bytes; use --raw to print the full response>")


def answer_text(body: str) -> str | None:
    """The answer from a JSON response ({"answer": ...}) or a Strands SSE stream (text deltas), else None."""
    try:
        data = json.loads(body)
        return data.get("answer") or data.get("result") if isinstance(data, dict) else None
    except ValueError:
        pass
    parts = []
    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except ValueError:
            continue
        delta = event.get("event", {}).get("contentBlockDelta", {}).get("delta", {}) if isinstance(event, dict) else {}
        if isinstance(delta.get("text"), str):
            parts.append(delta["text"])
    return "".join(parts) or None


def teardown(args, s: boto3.Session):
    iam, ec2, ctl, state = s.client("iam"), s.client("ec2"), s.client("bedrock-agentcore-control"), load()
    if state.get("runtimeId"):
        ctl.delete_agent_runtime(agentRuntimeId=state["runtimeId"])
        for _ in range(60):
            try:
                ctl.get_agent_runtime(agentRuntimeId=state["runtimeId"])
                time.sleep(10)
            except ctl.exceptions.ResourceNotFoundException:
                break
    if state.get("roleName"):
        try:
            iam.delete_role_policy(RoleName=state["roleName"], PolicyName="inline")
            iam.delete_role(RoleName=state["roleName"])
        except iam.exceptions.NoSuchEntityException:
            pass
    if state.get("securityGroup"):
        for _ in range(30):  # runtime ENIs are released asynchronously
            try:
                ec2.delete_security_group(GroupId=state["securityGroup"])
                break
            except ec2.exceptions.ClientError:
                time.sleep(20)
    STATE.unlink(missing_ok=True)
    print("removed")


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("setup")
    a.add_argument("--image", required=True)
    a.add_argument("--memory-endpoint", required=True)
    a.add_argument("--env", action="append")
    a = sub.add_parser("update-env")
    a.add_argument("--env", action="append", required=True)
    a = sub.add_parser("invoke")
    a.add_argument("--prompt", required=True)
    a.add_argument("--session")
    a.add_argument("--actor", default="user-1")
    a.add_argument("--raw", action="store_true", help="print the full response (may contain recalled end-user data)")
    sub.add_parser("teardown")
    args = p.parse_args()
    {"setup": setup, "update-env": update_env, "invoke": invoke, "teardown": teardown}[args.cmd](args, boto3.Session())


if __name__ == "__main__":
    main()
