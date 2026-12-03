# sample-agentcore-china-regions-memory

English | [简体中文](README.zh-CN.md)

Memory for **Amazon Bedrock AgentCore** in the AWS China Regions (Ningxia `cn-northwest-1` / Beijing `cn-north-1`). Tested in `cn-northwest-1`; `cn-north-1` uses the same templates but the current version has not been tested there.

AgentCore in the China Regions offers Runtime, Gateway, Identity, Code Interpreter, Browser and Observability, but not Memory. This repository deploys a Memory service into your own account that is wire-compatible with the AgentCore Memory API: short-term memory plus long-term memory with the semantic, userPreference, summary and episodic (with reflection) strategies. On the agent side you install one Python package (`sdk/`) and set one environment variable; your Memory code stays unchanged.

## Disclaimer

This is sample code for demonstration and learning purposes. It is not intended for production use without review, testing and hardening. Evaluate it against your own security, compliance, availability and cost requirements before using it with real data. The AWS resources it creates (Aurora, ECS Fargate, API Gateway, NLB, VPC endpoints, NAT gateways and so on) are billed while they exist. Security responsibilities are shared as described in the [AWS Shared Responsibility Model](https://aws.amazon.com/compliance/shared-responsibility-model/).

## Why this project

AgentCore in the China Regions offers Runtime, Gateway, Identity, Code Interpreter, Browser and Observability, but not Memory. This project runs in your own account and **implements the AgentCore Memory API itself**. Long-term memory is built on the open-source [mem0](https://github.com/mem0ai/mem0) and Aurora PostgreSQL (pgvector), so agents written for the global Regions can use Memory in the China Regions as they are.

### 1. Compatible with the global API: small changes to move here, small changes to move back

- **All 21 Memory APIs**:
  - Control plane (5): CreateMemory, GetMemory, UpdateMemory, DeleteMemory, ListMemories
  - Data plane (16):
    - Short-term memory (events): CreateEvent, GetEvent, ListEvents, DeleteEvent, ListSessions, ListActors
    - Long-term memory (records): RetrieveMemoryRecords, ListMemoryRecords, GetMemoryRecord, DeleteMemoryRecord, BatchCreate / BatchUpdate / BatchDeleteMemoryRecords
    - Extraction and ingestion: StartMemoryExtractionJob, ListMemoryExtractionJobs, IngestData
- **Compatible at the wire level**: request paths, fields, status codes, error types and ID formats match the AWS SDK service definitions. The semantic, userPreference, summary and episodic (with reflection) strategies and the namespace rules behave as in the global Regions.
- **Three changes to bring a global agent over**; the Memory code itself stays unchanged:

  | # | Change | Notes |
  |---|---|---|
  | 1 | Add the `agentcore-cn` dependency | Python package in `sdk/` |
  | 2 | Set `AGENTCORE_CN_MEMORY_ENDPOINT` on the Runtime and use VPC network mode; give the Runtime execution role `execute-api:Invoke` on the Memory API and list it in `memoryAllowedPrincipals` | Configuration and IAM only, no code |
  | 3 | Swap the model loader (only if the agent used Bedrock) | Point it at an OpenAI-compatible endpoint reachable from the VPC |

  Tested to work unchanged: bedrock-agentcore `MemoryClient`, Strands `AgentCoreMemorySessionManager`, LangGraph `langgraph-checkpoint-aws`, boto3.
- **When native Memory launches in the China Regions**: remove `agentcore-cn` and the environment variable and the calls go to the native endpoint again, with no agent code changes. Existing records can be moved over with the same API.

### 2. No impact on other AgentCore components

- **Only Memory is taken over**: `agentcore-cn` hooks into the AWS SDK just before a request is sent and rewrites the endpoint of these 21 Memory operations only. Runtime, Gateway, Identity, Code Interpreter and Browser calls still go to the native China-Region endpoints.
- **No SDK changes, no framework forks**: it takes effect only when the package is installed and the environment variable is set; without the variable it does nothing.
- **IAM identity as before**: Memory requests are SigV4-signed with the caller's own IAM credentials and checked by a private API Gateway (`AWS_IAM` authorization): the resource policy admits only the listed role ARNs (others are explicitly denied); callers should also have `execute-api:Invoke` in their own role policy (required cross-account). No extra API keys.
- **Deployed separately**: the Memory service is its own set of CDK stacks and does not change any AgentCore resource in your account; deleting the stacks leaves the other components untouched.

### 3. Data stays inside your VPC

- **No public entry point**: the entry point is a private API Gateway reachable only through an `execute-api` interface VPC endpoint in the deployment VPC; the internal NLB behind it only accepts traffic from the API Gateway VPC link. Agent-to-Memory traffic never leaves the VPC.
- **Data stays in your account**: short-term events and long-term records live in Aurora PostgreSQL in private subnets, encrypted at rest with automated backups; the account owner decides how long data is kept and when it is deleted.
- **Only model calls leave the VPC**: extraction and retrieval call a chat model and an embedding model at an endpoint you choose. With an in-country model service or a model hosted in your VPC, data never leaves China.

### How it is built

| Part | Implementation |
|---|---|
| API service | Built in-house (FastAPI); implements the 21 APIs above; runs on ECS Fargate behind a private API Gateway (`AWS_IAM`) and an internal NLB |
| Short-term memory | Events, sessions and extraction jobs in purpose-built tables in Aurora PostgreSQL |
| Long-term memory | Built on **mem0**: semantic and userPreference use mem0 for extraction (mem0 only adds records and skips exact duplicates); summary, episodic and reflection use our own prompts and also write to mem0. All records live in mem0's pgvector collection in the same Aurora cluster and are retrieved by vector similarity (blended with BM25 when keywords match) |
| Extraction scheduling | In-house worker that runs extraction asynchronously: bursts of events are merged into one extraction, failures are retried. Jobs are claimed with `SKIP LOCKED`, so replicas don't pick the same job concurrently; a job stuck `RUNNING` for more than 15 minutes is re-queued, so a very slow job can run again |
| Client | `agentcore-cn` (Python), which only rewrites the Memory operations' endpoint and signs them for `execute-api` |
| Models | Chat and embedding through OpenAI-compatible endpoints of your choice |

mem0 is pinned to `mem0ai==2.2.1` with telemetry disabled. See [design · dependencies and upgrades](docs/design-en.html#deps) for upgrading mem0, and [the design document](docs/design-en.html#overview) for the full design and a comparison with common approaches.

## Compatibility

The service implements the Amazon Bedrock AgentCore Memory API at the wire level (same paths, fields, status codes, error types and ID formats), so the official SDKs call it unchanged.

| Area | Supported |
|---|---|
| Control plane (5) | CreateMemory, GetMemory, UpdateMemory, DeleteMemory, ListMemories |
| Data plane (16) | CreateEvent, GetEvent, ListEvents, DeleteEvent, ListSessions, ListActors, RetrieveMemoryRecords, ListMemoryRecords, GetMemoryRecord, DeleteMemoryRecord, BatchCreateMemoryRecords, BatchUpdateMemoryRecords, BatchDeleteMemoryRecords, StartMemoryExtractionJob, ListMemoryExtractionJobs, IngestData |
| Strategies | semantic, userPreference, summary, episodic (with reflection), custom overrides; self-managed strategies are stored but not executed |

Known differences from the native service:

- Tagging APIs (TagResource, UntagResource, ListTagsForResource) are not implemented; `tags` on CreateMemory are stored only.
- Recalled memory is untrusted model input: records are extracted by a model from end-user conversations and replayed into the agent's prompt. Authorize sensitive tools (refunds, permission changes) on the server side from the verified identity, never from model output or memory content.
- Authorization is per API, not per memory or actor: API Gateway admits the IAM roles listed in `memoryAllowedPrincipals` (same-account listed roles are admitted by the resource policy alone); `bedrock-agentcore:*` permissions do not apply, and an admitted caller can access every memory. Cross-account access has not been tested.
- Long-term records are produced by the configured model and prompts (OpenAI-compatible endpoint), so their wording and number differ from the native service. mem0 only adds records, so near-duplicates can appear; reflection insights are written right after the episode, in the same extraction job.
- `encryptionKeyArn` and `streamDeliveryResources` are stored but not used (Aurora uses an AWS managed key; no stream delivery).
- DeleteMemory deletes events with the memory; long-term records are deleted best-effort.
- ListMemoryRecords uses offset pagination (stable order up to `MEMORY_LIST_SCAN_LIMIT` records per scope).

Details: [design · limitations](docs/design-en.html#gap).

## Documentation

The guides are single-file HTML pages under `docs/` that can be read offline, in English (`-en`) and Chinese (`-zh`).

| Document | Contents |
|---|---|
| [`docs/design-en.html`](docs/design-en.html) | Design: architecture, how each component works, observable behaviour, limitations |
| [`docs/deploy-en.html`](docs/deploy-en.html) | Deployment guide: prerequisites, step-by-step deployment, verification, acceptance, operations and troubleshooting |
| [`docs/guidance-en.html`](docs/guidance-en.html) | Developer guide: how to integrate, acceptance criteria, API reference, a step-by-step customer-service agent sample |

Chinese editions: [`docs/design-zh.html`](docs/design-zh.html), [`docs/deploy-zh.html`](docs/deploy-zh.html), [`docs/guidance-zh.html`](docs/guidance-zh.html).

## Repository layout

```
components/memory/          Memory service (API + extraction worker; FastAPI + mem0 + Aurora PostgreSQL/pgvector) and unit tests
sdk/                        agentcore-cn: Python client routing (a botocore hook that rewrites only the Memory operations)
infra/                      CDK (TypeScript, aws-cn partition): build / foundation / memory stacks
scripts/build-images.sh     Builds and pushes the images with CodeBuild in the China Region (no local Docker needed)
examples/memory-cs-agent/   Customer-service agent sample (AgentCore Runtime, VPC mode) and scripts to create the Memory and Runtime
examples/memory-hands-on/   Hands-on scripts: create a Memory, chat locally, inspect records, invoke the Runtime
examples/memory-langgraph/  LangGraph example: langgraph-checkpoint-aws short-term (checkpointer) and long-term (store) memory
tests/live/                 Live verification scripts (Runtime test bed, strategy and expiry probes)
```

What each example shows and where to start: [developer guide · examples](docs/guidance-en.html#examples).

## Quick start

1. Deploy the build / foundation / memory stacks with the [deployment guide](docs/deploy-en.html). The model endpoint must be reachable from the VPC.
2. Follow the [developer guide · Sample](docs/guidance-en.html#sample) to build the sample agent, create the Memory and the Runtime, and run the five acceptance checks.

Clone the repository with git (or ship it with its `.git` directory): `scripts/build-images.sh` packages the source with `git ls-files`.

## Local tests (no AWS needed)

```bash
(cd components/memory && pip install -e ../../sdk -e '.[test]' && pytest -q)   # embedded PostgreSQL + pgvector
(cd sdk && pip install -e '.[test]' && pytest -q)
cd infra && npm ci && npm test
```

## Security

The Memory API is a private API Gateway REST API with `AWS_IAM` authorization on every method: API Gateway verifies the caller's SigV4 signature and evaluates IAM; the service itself has no authentication code. The resource policy allows `execute-api:Invoke` only through the `execute-api` interface endpoint the stack creates in your VPC (private DNS disabled, so other `execute-api` traffic in a shared VPC is unaffected) and only for the IAM role ARNs in `-c memoryAllowedPrincipals`. That parameter is required outside `testMode` (synth fails without it) and fails closed: unlisted callers get 403 from API Gateway. Callers should also have `execute-api:Invoke` on `<MemoryApiArn>/prod/*/*` in their own role policy. Keep the list of caller role ARNs as small as possible. Callers reach API Gateway over HTTPS with the API Gateway certificate (no certificate to provide); API Gateway reaches the service over HTTP inside the VPC through a VPC link and an internal NLB that has no inbound rules. API Gateway access logging is not enabled (it needs the account-wide API Gateway CloudWatch role); the service writes one audit line per call with the caller ARN passed by API Gateway. See [docs/deploy-en.html](docs/deploy-en.html#allowlist).

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
