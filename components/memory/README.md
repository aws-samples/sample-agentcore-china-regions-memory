# AgentCore Memory（中国区自建版）

中国区 AgentCore 没有 Memory。本组件是一个与原生 **AgentCore Memory API 线协议兼容**的服务：
HTTP 路径、JSON 字段、状态码、错误类型均按 botocore `bedrock-agentcore` / `bedrock-agentcore-control` service model 实现，
配合 [`agentcore-cn`](../../sdk) 胶水包，迁移过来的应用**无需修改代码**（`MemoryClient`、`MemorySessionManager`、
Strands `AgentCoreMemorySessionManager`、LangGraph `langgraph-checkpoint-aws`（`AgentCoreMemorySaver` / `AgentCoreMemoryStore`）、直接用 boto3 的代码都可以原样运行）。

```
Agent (AgentCore Runtime, VPC 模式)
  └─ boto3 bedrock-agentcore ──(agentcore-cn: 仅 Memory 操作, SigV4 execute-api)──► 私有 API Gateway (AWS_IAM)
                                                       ──VPC link──► 内网 NLB ──► memory api (ECS Fargate)
                                                                              │        │
                                         原生 Identity / Code Interpreter …   │        ▼
                                         仍走中国区 AgentCore 端点             │   Aurora PostgreSQL + pgvector
                                                                              │    ├─ memories / events / extraction_jobs
                                                                memory worker ┘    └─ mem0 向量表（长期记录）
```

## 存储设计

| AgentCore 概念 | 存储 |
|---|---|
| Memory 资源、策略配置 | 表 `memories` |
| 短期记忆（事件、分支、事件 metadata） | 表 `events`（`branch_name` + `root_event_id` 表示分支） |
| 长期记忆记录 | **全部交给 mem0 OSS**（`mem0ai==2.2.1`，pgvector 后端，同一个数据库） |
| 抽取任务 | 表 `extraction_jobs`（`FOR UPDATE SKIP LOCKED` 队列，无需 SQS） |

长期记录与 mem0 的映射：

| AgentCore | mem0 |
|---|---|
| `memoryRecordId` | `"mem-" + mem0 memory id`（满足原生 `mem-…`、40–50 字符的格式） |
| `memoryId` | mem0 `user_id`（每个 Memory 资源一个作用域） |
| 记录的第一个 namespace | mem0 `agent_id`（mem0 抽取时对照的已有记录、相同内容的跳过都限于同一 namespace） |
| `namespaces` / `memoryStrategyId` / `timestamp` | metadata `acn_namespaces` / `acn_strategy` / `acn_ts` |
| 用户 metadata | metadata `m.<key>` |
| `recordExpirySpecification` | mem0 `expiration_date`（过期记录在检索中隐藏） |

namespace 前缀匹配：mem0 的过滤语言只有 `contains`（pgvector 上是 `LIKE '%x%'`），没有"以…开头"。
服务把每个 namespace 存成 `^<namespace>$`（字段 `acn_ns`），`contains "^<prefix>"` 即等价于严格前缀匹配；
`namespacePath` 用 `^<path>$` 或 `^<path>/` 实现按路径层级匹配。

## 短期事件过期（eventExpiryDuration）

与原生一致，事件超过 memory 的 `eventExpiryDuration`（3–365 天）后不再可见：
- **读取时过滤**：`ListEvents` / `GetEvent` / `ListSessions` / `ListActors` 立即隐藏过期事件；
- **定时删除**：worker 每 `HOUSEKEEPING_SECONDS`（默认 600 秒）物理删除过期事件，按 `EXPIRY_BATCH_SIZE`（默认 1000）
  分批提交，避免长事务锁表；多个 worker 通过 Postgres advisory lock 保证同一时刻只有一个在清理。
  同一轮还会清理 1 天前完成的抽取任务、重置卡住超过 15 分钟的任务。
- 长期记录不受 `eventExpiryDuration` 影响（与原生一致），其过期由 `recordExpirySpecification` 控制。

## 策略（抽取）

`CreateEvent` 写入后入队，worker 在 `EXTRACTION_DELAY_SECONDS`（默认 5 秒）防抖后按会话批量处理，最终一致（与原生相同）。
`extractionMode=SKIP` 或事件中没有 `conversational` 内容时不入队。

| 策略 | 实现 |
|---|---|
| `semanticMemoryStrategy` | mem0 `add(infer=True)`，自带事实抽取；只新增记录，与已有记录完全相同的内容跳过 |
| `userPreferenceMemoryStrategy` | mem0 `add(infer=True)`，使用偏好抽取指令 |
| `summaryMemoryStrategy` | 本服务 prompt 生成滚动摘要，每个 namespace 维护一条记录（`add(infer=False)` / `update`） |
| `episodicMemoryStrategy` | 本服务 prompt 生成 episode，每个会话一条（后续批次合并更新，需要 namespace 含 `{sessionId}`）；reflection 从同一 actor 最近 episodes 生成洞察，逐行原样写入（`add(infer=False)`）reflection namespace |
| `customMemoryStrategy`（semantic / summary / userPreference / episodic override） | 同上，`appendToPrompt` 追加到对应阶段的指令 |
| `selfManagedConfiguration` | **不执行**（原生依赖 SNS + S3 投递），配置会保存并在 GetMemory 中返回 |

namespace 模板变量：`{actorId}`、`{sessionId}`、`{memoryStrategyId}`，以及 `CreateEvent.extractionConfig.namespaceVariables` 中的自定义变量。

## API 覆盖

| 控制面（`bedrock-agentcore-control`） | 数据面（`bedrock-agentcore`） |
|---|---|
| CreateMemory, GetMemory, UpdateMemory（增删改策略、indexedKeys、namespaceKeys）, DeleteMemory, ListMemories | CreateEvent, GetEvent, DeleteEvent, ListEvents（分支 / includeParentBranches / 事件 metadata 过滤 / 分页）, ListSessions, ListActors, RetrieveMemoryRecords, ListMemoryRecords, GetMemoryRecord, DeleteMemoryRecord, BatchCreate/Update/DeleteMemoryRecords, ListMemoryExtractionJobs, StartMemoryExtractionJob（重跑失败任务）, IngestData（内容直接进入长期抽取，不写事件）（共 16 个） |

数据面接受 memoryId 或完整 Memory ARN（`arn:aws-cn:bedrock-agentcore:<region>:<account>:memory/<id>`）。

## 与原生 AgentCore Memory 的差异

- **抽取质量取决于所配置的模型**（任意 OpenAI 兼容模型），prompt 不同于原生，结果不会逐字一致。
- `namespace` 默认是**前缀匹配**。botocore 和较新的 `bedrock-agentcore` SDK 文档把 `namespace` 描述为精确匹配；
  需要时设 `MEMORY_NAMESPACE_MATCH=exact`。
- 记录 metadata 过滤：`CONTAINS` + `stringListValue` 多值时由服务端在 Python 中二次过滤；`EQUALS_TO` 等比较在 pgvector 上执行。
- `ListMemoryRecords` 分页基于偏移量（mem0 `get_all` 不支持游标），超大命名空间下翻页成本线性增长。
- `RetrieveMemoryRecords` 一次返回 `topK` 条，不分页。
- 不支持：记录流式投递（`streamDeliveryResources` 只保存不投递）、KMS 客户托管密钥（`encryptionKeyArn` 只保存；请用 Aurora 存储加密）、memory 资源 tag API。跨账号访问未测试。
- mem0 的实体加分依赖 spaCy 英文模型，BM25 不装 spaCy 也会按原文做全文检索（中文基本不命中）；镜像默认不安装 spaCy（中文场景以向量检索为主），需要时安装固定版本 `pip install "mem0ai[nlp]==2.2.1" "spacy==3.8.7"`，并预置 `python -m spacy download en_core_web_sm-3.8.0 --direct`。
- `EMBEDDING_DIMS` 决定 mem0 向量表维度，**首次启动后不能修改**（换模型需新建 `MEM0_COLLECTION`）。
- 重名 `CreateMemory` 返回 `ValidationException`（"already exists"）：与原生一致，SDK 的 `create_or_get_memory` 依赖这个错误码。

## 中国区实测中的兼容处理

- **Strands 事件解包**：`AgentCoreMemorySessionManager` 把每轮消息以 JSON SessionMessage 写入事件，worker 抽取前取出纯文本。
- **temperature**：部分较新的模型不接受 temperature，只有设置 `LLM_TEMPERATURE` 才会传。
- **模型只支持 OpenAI 兼容端点**：global 区的 Bedrock 在中国区只能用长期访问密钥调用，本方案不支持；`LLM_PROVIDER` / `EMBEDDING_PROVIDER` 设成 `openai` 以外的值时服务直接拒绝启动。

## 部署（ECS Fargate，见 `infra/`）

同一个镜像运行两个服务：

| 服务 | 命令 | 端口 | 健康检查 | 实例数 |
|---|---|---|---|---|
| api | `agentcore-cn-memory api` | 8080 | `GET /ping` | ≥2，挂内网 NLB（前面是私有 API Gateway） |
| worker | `agentcore-cn-memory worker` | — | — | ≥1（可多副本，任务用 SKIP LOCKED 认领） |

镜像 ENTRYPOINT 已是 `agentcore-cn-memory`，ECS 的 command 只传子命令（`api` / `worker`）。

两者启动时都会执行数据库迁移（advisory lock 串行化）。也可单独运行 `agentcore-cn-memory migrate`。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATABASE_URL` | — | `postgresql://user:pass@host:5432/db`（Aurora PostgreSQL，需 `vector` 扩展）；未设置时由 `PGHOST` / `PGPORT` / `PGDATABASE` / `PGUSER` / `PGPASSWORD` 拼接（CDK 部署使用这种方式） |
| `AWS_REGION` | `cn-north-1` | 用于生成 ARN（`aws-cn` 分区） |
| `MEMORY_ACCOUNT_ID` | `000000000000` | 生成 Memory ARN 的账号 ID（CDK 部署时设为部署账号） |
| `LLM_PROVIDER` | `openai` | 只支持 `openai`（任意 OpenAI 兼容端点）；其他值拒绝启动 |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 必填 / — / 必填 | 抽取 / 摘要用的模型，任意 OpenAI 兼容服务；不设置时 api / worker 拒绝启动 |
| `EMBEDDING_PROVIDER` | 同 `LLM_PROVIDER` | 只支持 `openai`；其他值拒绝启动 |
| `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` / `EMBEDDING_MODEL` / `EMBEDDING_DIMS` | 同 LLM / 同 LLM / 必填 / `1024` | OpenAI 兼容 `/v1/embeddings` |
| `LLM_TEMPERATURE` | 空 | 设置后才传 temperature（部分较新的模型不接受） |
| `MEM0_COLLECTION` | `agentcore_memory_records` | mem0 向量表名 |
| `MEM0_HISTORY_DB` | `/tmp/mem0_history.db` | mem0 本地历史库（SQLite）路径 |
| `MEMORY_LIST_SCAN_LIMIT` | `10000` | `ListMemoryRecords` 每次最多扫描的记录数（扫描后按时间倒序再分页；超过上限时顺序不再保证，日志会告警） |
| `MEMORY_NAMESPACE_MATCH` | `prefix` | `prefix` 或 `exact` |
| `MEMORY_SEARCH_THRESHOLD` | `0.0` | mem0 检索阈值，在混合打分前按余弦相似度过滤 |
| `EXTRACTION_DELAY_SECONDS` / `WORKER_POLL_SECONDS` / `WORKER_MAX_ATTEMPTS` | `5` / `2` / `3` | worker 调优 |
| `HOUSEKEEPING_SECONDS` / `EXPIRY_BATCH_SIZE` | `600` / `1000` | 过期事件清理间隔与每批删除行数 |
| `PORT` | `8080` | api 端口 |
| `HOST` | `127.0.0.1` | api 监听地址；容器镜像里设为 `0.0.0.0`，由安全组控制访问（只放行 NLB） |

密钥（`LLM_API_KEY`、数据库密码）放 Secrets Manager，由 ECS 注入。

服务本身**不做认证**，没有认证相关的变量：部署时由前面的私有 API Gateway（`AWS_IAM`）验 SigV4 并评估 IAM。API Gateway 把已验证的调用方 ARN 放进请求头 `X-AgentCore-CN-Caller`，服务只用它写审计日志 `audit caller=… operation=… memory=… status=…`。

### 网络与 IAM

- 入口：私有 API Gateway（端点类型 PRIVATE，`AWS_IAM`），只能经部署 VPC 内的 `execute-api` 接口终端节点（私有 DNS 关闭）访问；资源策略只放行该终端节点来的、`memoryAllowedPrincipals` 列出的 IAM 角色。`{proxy+}` 经 VPC link 转给内网 NLB（TCP 8080，安全组无入站规则，只接 VPC link 流量），任务安全组只放行 NLB。
- 调用方到 API Gateway 是 HTTPS（API Gateway 的证书，不需要自备证书）；API Gateway 之后是 VPC 内的 HTTP。
- api / worker 任务角色**不需要额外 AWS 权限**（认证在 API Gateway）。
- worker 需要出站访问 LLM / embedding 端点。
- AgentCore Runtime 用 **VPC 网络模式**（部署 VPC 的私有子网），安全组允许出站 443 到 VPC CIDR（`execute-api` 终端节点）。
- Runtime 执行角色要在 `memoryAllowedPrincipals` 里；建议同时给它 `execute-api:Invoke` 身份策略（资源 `<MemoryApiArn>/prod/*/*`）。
- Runtime 环境变量加 `AGENTCORE_CN_MEMORY_ENDPOINT=<MemoryEndpoint>`（`https://<rest-api-id>-<vpce-id>.execute-api.<region>.amazonaws.com.cn/prod`），依赖里加 `agentcore-cn`。

## 本地开发

```bash
echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)" > .env   # 本地数据库密码，.env 不入库
docker compose up --build            # postgres + api(127.0.0.1:8080) + worker，LLM_* / EMBEDDING_* 取自当前 shell
export AGENTCORE_CN_MEMORY_ENDPOINT=http://localhost:8080
python your_agent.py                 # 安装了 agentcore-cn 即自动路由
```

本地服务没有认证（前面没有 API Gateway，SDK 的签名不会被校验），端口只发布在 127.0.0.1，不要把它暴露到网络。

## 测试

测试使用内嵌 PostgreSQL + pgvector（`pgserver`）、**真实 mem0**、假的 LLM / embedding，
并用**未修改的** `bedrock_agentcore.memory.MemoryClient` / `MemorySessionManager` 和 boto3 通过 `agentcore-cn` 访问服务。

```bash
pip install -e ../../sdk -e '.[test]'
pytest -q tests
```

`tests/test_langgraph.py` 用未修改的 `langgraph-checkpoint-aws` 验证 saver / store，需要先 `pip install -r ../../examples/memory-langgraph/requirements.txt`，否则跳过。
