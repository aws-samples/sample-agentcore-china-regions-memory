# sample-agentcore-china-regions-memory

[English](README.md) | 简体中文

在亚马逊云科技中国区（宁夏 cn-northwest-1 / 北京 cn-north-1）为 **Amazon Bedrock AgentCore** 提供 Memory 能力。已在 cn-northwest-1 实测；cn-north-1 使用相同的模板，当前版本未在该区域实测。

中国区的 AgentCore 已有 Runtime、Gateway、Identity、Code Interpreter、Browser、Observability，但没有 Memory。本仓库在客户账号里部署一个与 AgentCore Memory API 兼容的 Memory 服务（短期记忆 + 长期记忆，semantic / userPreference / summary / episodic + reflection 策略），agent 侧只需安装一个 Python 包（`sdk/`）、设置一个环境变量即可使用，Memory 相关代码不用改。

## 免责声明

本仓库是演示和学习用途的示例代码，未经审查、测试和加固，不适合直接用于生产环境。用于真实数据之前，需要结合自身的安全、合规、可用性和成本要求评估；它创建的 AWS 资源（Aurora、ECS Fargate、API Gateway、NLB、VPC 终端节点、NAT 网关等）在存在期间持续计费，由账号所有者管理。安全责任的划分见 [AWS 责任共担模型](https://aws.amazon.com/compliance/shared-responsibility-model/)。

## 为什么用这个项目

中国区的 AgentCore 有 Runtime、Gateway、Identity、Code Interpreter、Browser、Observability，但没有 Memory。本项目部署在客户自己的账号里，**直接实现 AgentCore Memory 的 API**。长期记忆基于开源的 [mem0](https://github.com/mem0ai/mem0) 和 Aurora PostgreSQL（pgvector）实现，让 global 区写好的 agent 原样在中国区用上 Memory。

### 1. API 与 global 兼容：迁过来改动小，将来切回原生也改动小

- **覆盖全部 21 个 Memory API**：
  - 控制面 5 个：CreateMemory、GetMemory、UpdateMemory、DeleteMemory、ListMemories
  - 数据面 16 个：
    - 短期记忆（事件）：CreateEvent、GetEvent、ListEvents、DeleteEvent、ListSessions、ListActors
    - 长期记忆（记录）：RetrieveMemoryRecords、ListMemoryRecords、GetMemoryRecord、DeleteMemoryRecord、BatchCreate / BatchUpdate / BatchDeleteMemoryRecords
    - 抽取与导入：StartMemoryExtractionJob、ListMemoryExtractionJobs、IngestData
- **兼容到线协议这一层**：请求路径、字段、状态码、错误类型、ID 格式都和 AWS SDK 的服务定义一致。semantic、userPreference、summary、episodic（含 reflection）四种策略和 namespace 规则都和 global 相同。
- **从 global 迁过来，代码只改三处**，Memory 相关代码一行不动：

  | # | 改什么 | 说明 |
  |---|---|---|
  | 1 | 多装一个依赖 `agentcore-cn` | Python 包，位于 `sdk/` |
  | 2 | Runtime 设环境变量 `AGENTCORE_CN_MEMORY_ENDPOINT`，网络改为 VPC 模式；执行角色加上对 Memory API 的 `execute-api:Invoke`，并写进部署参数 `memoryAllowedPrincipals` | 只是配置和 IAM，不改代码 |
  | 3 | 换模型加载（只有原来用 Bedrock 时才需要） | 改成 VPC 能访问到的 OpenAI 兼容端点 |

  已实测可以原样使用：bedrock-agentcore `MemoryClient`、Strands `AgentCoreMemorySessionManager`、LangGraph `langgraph-checkpoint-aws`、boto3。
- **中国区上线原生 Memory 后**：卸掉 `agentcore-cn`、删掉环境变量，调用就回到原生端点，agent 代码不用改。已有记录可以用同一套 API 迁移过去。

### 2. 不影响其他 AgentCore 组件

- **只接管 Memory**：`agentcore-cn` 挂在 AWS SDK 发请求之前，按操作名只改写这 21 个 Memory 操作的地址。Runtime、Gateway、Identity、Code Interpreter、Browser 的调用照常发往中国区原生端点。
- **不改 SDK，不 fork 框架**：装上包并设了环境变量才生效；不设环境变量时什么都不做。
- **身份沿用 IAM**：Memory 请求用调用方自己的 IAM 凭证做 SigV4 签名，由私有 API Gateway（`AWS_IAM` 授权）校验：资源策略只放行列出的角色 ARN（未列出的显式拒绝），建议调用方角色同时有对该 API 的 `execute-api:Invoke` 权限（跨账号时必须有）。不需要另发 API key。
- **独立部署**：Memory 服务是单独的 CDK 栈，不改动账号里任何 AgentCore 资源；删掉这些栈，其他组件也不受影响。

### 3. 数据留在 VPC 内

- **没有公网入口**：入口是私有 API Gateway，只能经部署 VPC 内的 `execute-api` 接口终端节点访问；后面的内网 NLB 只接受 API Gateway VPC link 的流量。agent 到 Memory 的流量全程在 VPC 内。
- **数据在自己的账号里**：短期事件和长期记录都存放在私有子网的 Aurora PostgreSQL 中，存储加密、自动备份，保留多久、什么时候删由账号所有者决定。
- **只有模型调用会出 VPC**：抽取和检索要调用 chat / embedding 模型，模型端点自选。用境内模型服务或 VPC 内自建模型时，数据全程不出境。

### 实现方式

| 部分 | 实现 |
|---|---|
| API 服务 | 自研（FastAPI），实现上面的 21 个 API，部署在 ECS Fargate 上，前面是私有 API Gateway（`AWS_IAM`）和内网 NLB |
| 短期记忆 | 事件、会话、抽取任务存在 Aurora PostgreSQL 的自建表里 |
| 长期记忆 | 基于 **mem0**：semantic、userPreference 交给 mem0 抽取（mem0 只新增记录，完全相同的内容跳过）；summary、episodic、reflection 用自写的 prompt 生成，结果也写入 mem0。记录统一存放在 mem0 的 pgvector 集合（同一个 Aurora）里，检索用向量相似度（有关键词命中时与 BM25 混合打分） |
| 抽取调度 | 自研 worker，异步执行抽取：短时间内的连续事件合并成一次抽取，失败自动重试。任务用 `SKIP LOCKED` 认领，多个副本不会同时领到同一个任务；处于 `RUNNING` 超过 15 分钟的任务会被重新排队，所以特别慢的任务可能再执行一次 |
| 客户端 | `agentcore-cn`（Python），只改写 Memory 操作的地址，并改为按 `execute-api` 签名 |
| 模型 | chat 和 embedding 都通过 OpenAI 兼容端点调用，端点自选 |

mem0 的版本锁定为 `mem0ai==2.2.1`，遥测已关闭。升级 mem0 的步骤见 [设计说明 · 依赖与升级](docs/design-zh.html#deps)；详细的设计和与常见方案的对比见 [设计说明](docs/design-zh.html#overview)。

## 兼容性

服务在线协议层面实现了 Amazon Bedrock AgentCore Memory API（路径、字段、状态码、错误类型、ID 格式一致），官方 SDK 不用改就能调用。

| 方面 | 支持情况 |
|---|---|
| 控制面（5） | CreateMemory、GetMemory、UpdateMemory、DeleteMemory、ListMemories |
| 数据面（16） | CreateEvent、GetEvent、ListEvents、DeleteEvent、ListSessions、ListActors、RetrieveMemoryRecords、ListMemoryRecords、GetMemoryRecord、DeleteMemoryRecord、BatchCreateMemoryRecords、BatchUpdateMemoryRecords、BatchDeleteMemoryRecords、StartMemoryExtractionJob、ListMemoryExtractionJobs、IngestData |
| 策略 | semantic、userPreference、summary、episodic（含 reflection）、custom override；self-managed 策略只保存配置、不执行 |

与原生服务的已知差异：

- 不提供 tag API（TagResource、UntagResource、ListTagsForResource）；CreateMemory 的 `tags` 只保存。
- 召回的记忆是不可信的模型输入：记录由模型从终端用户的对话中抽取，再注入 agent 的 prompt。退款、权限变更这类敏感工具要在服务端按已验证的身份授权，不能依赖模型输出或记忆内容。
- 授权粒度是整个 API，不区分 memory / actor：API Gateway 放行 `memoryAllowedPrincipals` 中列出的 IAM 角色（同账号的已列出角色由资源策略直接放行）；`bedrock-agentcore:*` 权限不生效，被放行的调用方可以访问所有 memory。跨账号访问未测试。
- 长期记录由所配置的模型和 prompt 生成（OpenAI 兼容端点），措辞和条数与原生不同；mem0 只做新增，可能出现近似重复；reflection 洞察在同一个抽取任务里紧接 episode 生成。
- `encryptionKeyArn`、`streamDeliveryResources` 只保存、不生效（Aurora 使用 AWS 托管密钥；不做流式投递）。
- DeleteMemory 会随 memory 删除事件；长期记录尽力删除。
- ListMemoryRecords 使用偏移分页（每个范围最多 `MEMORY_LIST_SCAN_LIMIT` 条内顺序稳定）。

详见 [设计说明 · 限制与注意事项](docs/design-zh.html#gap)。

## 文档

打开 `docs/` 下的 HTML（单文件，离线可读；中文 `-zh`，英文 `-en`）：

| 文档 | 内容 |
|---|---|
| [`docs/design-zh.html`](docs/design-zh.html) | 设计说明：架构、各组件如何工作、可观察的行为、限制与注意事项 |
| [`docs/deploy-zh.html`](docs/deploy-zh.html) | 部署手册：前置条件、部署步骤、验证、验收、运维排障 |
| [`docs/guidance-zh.html`](docs/guidance-zh.html) | 开发指南：接入方式、评判标准、API 接口、客服 agent 示例（可逐步重现） |

英文版：[`docs/design-en.html`](docs/design-en.html)、[`docs/deploy-en.html`](docs/deploy-en.html)、[`docs/guidance-en.html`](docs/guidance-en.html)。

## 目录

```
components/memory/      Memory 服务（API + 抽取 worker，FastAPI + mem0 + Aurora PostgreSQL/pgvector）及单元测试
sdk/                    agentcore-cn：Python 客户端路由（botocore 钩子，只改写 Memory 操作）
infra/                  CDK（TypeScript，aws-cn 分区）：build / foundation / memory 三个栈
scripts/build-images.sh 在中国区 CodeBuild 构建并推送镜像（本机不需要 Docker）
examples/memory-cs-agent/   客服 agent 示例（AgentCore Runtime，VPC 模式）及创建 Memory / Runtime 的脚本
examples/memory-hands-on/   上手脚本：创建 Memory、本地对话、查看记录、调用 Runtime
examples/memory-langgraph/  LangGraph 示例：langgraph-checkpoint-aws 的短期（checkpoint）与长期（store）记忆
tests/live/             线上验证脚本（Runtime 测试床、策略与过期探针）
```

每个示例演示什么、从哪里开始：[开发指南 · 示例一览](docs/guidance-zh.html#examples)。

## 快速开始

1. 按 [部署手册](docs/deploy-zh.html) 部署 build / foundation / memory 栈（模型端点需能从 VPC 访问）。
2. 按 [开发指南 · Sample](docs/guidance-zh.html#sample) 构建示例 agent、创建 Memory 和 Runtime，完成五项验收。

请用 git 获取本仓库（或连同 `.git` 目录一起拷贝）：`scripts/build-images.sh` 用 `git ls-files` 打包源码。

## 本地测试（不需要 AWS）

```bash
(cd components/memory && pip install -e ../../sdk -e '.[test]' && pytest -q)   # 内嵌 PostgreSQL + pgvector
(cd sdk && pip install -e '.[test]' && pytest -q)
cd infra && npm ci && npm test
```

## 安全

Memory API 是私有 API Gateway REST API，所有方法都用 `AWS_IAM` 授权：API Gateway 验证调用方的 SigV4 签名并评估 IAM，服务本身没有认证代码。资源策略只允许经本栈在部署 VPC 中创建的 `execute-api` 接口终端节点（私有 DNS 关闭，共享 VPC 里其他 `execute-api` 流量不受影响）、且属于 `-c memoryAllowedPrincipals` 中 IAM 角色 ARN 的调用。这个参数在非 `testMode` 下必填（不传时 synth 报错），默认拒绝：不在列表里的调用方由 API Gateway 返回 403。建议调用方自己的角色策略也允许对 `<MemoryApiArn>/prod/*/*` 的 `execute-api:Invoke`（跨账号时必须有）。调用方角色 ARN 的列表尽量小。调用方到 API Gateway 是 HTTPS（API Gateway 的证书，不需要自备证书）；API Gateway 经 VPC link 和没有入站规则的内网 NLB 以 VPC 内 HTTP 访问服务。API Gateway 访问日志未开启（需要账号级的 API Gateway CloudWatch 角色）；服务对每次调用记一行审计日志，含 API Gateway 传来的调用方 ARN。见 [docs/deploy-zh.html](docs/deploy-zh.html#allowlist)。

安全问题的报告方式详见 [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications)。

## 许可证

本项目采用 MIT-0 许可证，详见 [LICENSE](LICENSE) 文件。
