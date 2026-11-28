# sample-agentcore-china-regions-memory

[English](README.md) | 简体中文

在亚马逊云科技中国区（宁夏 cn-northwest-1 / 北京 cn-north-1）为 **Amazon Bedrock AgentCore** 提供 Memory 能力。

中国区的 AgentCore 已有 Runtime、Gateway、Identity、Code Interpreter、Browser、Observability，但没有 Memory。本仓库在你的账号里部署一个与 AgentCore Memory API 兼容的 Memory 服务（短期记忆 + 长期记忆，semantic / userPreference / summary / episodic + reflection 策略），agent 侧只需安装一个 Python 包（`sdk/`）、设置一个环境变量即可使用，Memory 相关代码不用改。

## 免责声明

本仓库是用于演示和学习的示例代码，未经你自己的审查、测试和加固，不适合直接用于生产环境。在用于真实数据之前，请按你自己的安全、合规、可用性和成本要求进行评估；它在你账号中创建的 AWS 资源（Aurora、ECS Fargate、ALB、NAT 网关等）在存在期间会持续计费，由你负责管理。安全责任的划分见 [AWS 责任共担模型](https://aws.amazon.com/compliance/shared-responsibility-model/)。

## 为什么用这个项目

中国区的 AgentCore 有 Runtime、Gateway、Identity、Code Interpreter、Browser、Observability，但没有 Memory。本项目部署在你自己的账号里，**直接实现 AgentCore Memory 的 API**。长期记忆基于开源的 [mem0](https://github.com/mem0ai/mem0) 和 Aurora PostgreSQL（pgvector）实现，让 global 区写好的 agent 原样在中国区用上 Memory。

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
  | 2 | Runtime 设环境变量 `AGENTCORE_CN_MEMORY_ENDPOINT`，网络改为 VPC 模式 | 只是配置，不改代码 |
  | 3 | 换模型加载（只有原来用 Bedrock 时才需要） | 改成 VPC 能访问到的 OpenAI 兼容端点 |

  已实测可以原样使用：bedrock-agentcore `MemoryClient`、Strands `AgentCoreMemorySessionManager`、boto3。
- **中国区上线原生 Memory 后**：卸掉 `agentcore-cn`、删掉环境变量，调用就回到原生端点，agent 代码不用改。已有记录可以用同一套 API 迁移过去。

### 2. 不影响其他 AgentCore 组件

- **只接管 Memory**：`agentcore-cn` 挂在 AWS SDK 发请求之前，按操作名只改写这 21 个 Memory 操作的地址。Runtime、Gateway、Identity、Code Interpreter、Browser 的调用照常发往中国区原生端点。
- **不改 SDK，不 fork 框架**：装上包并设了环境变量才生效；不设环境变量时什么都不做。
- **身份沿用 IAM**：调用方用原有的 IAM 角色证明身份，服务端按角色 ARN 允许列表放行。不需要另发 API key，也不用给角色加任何 Memory 权限。
- **独立部署**：Memory 服务是单独的 CDK 栈，不改动账号里任何 AgentCore 资源；删掉这些栈，其他组件也不受影响。

### 3. 数据留在你的 VPC 内

- **没有公网入口**：服务只挂在内网 ALB 后面，ALB 只放行 VPC 网段；agent 到 Memory 的流量全程在 VPC 内。
- **数据在你自己的账号里**：短期事件和长期记录都存放在私有子网的 Aurora PostgreSQL 中，存储加密、自动备份，保留多久、什么时候删由你决定。
- **只有模型调用会出 VPC**：抽取和检索要调用 chat / embedding 模型，模型端点由你自选。用境内模型服务或 VPC 内自建模型时，数据全程不出境。

### 实现方式

| 部分 | 实现 |
|---|---|
| API 服务 | 自研（FastAPI），实现上面的 21 个 API，部署在 ECS Fargate 上，前面是内网 ALB |
| 短期记忆 | 事件、会话、抽取任务存在 Aurora PostgreSQL 的自建表里 |
| 长期记忆 | 基于 **mem0**：semantic、userPreference 交给 mem0 抽取和去重合并；summary、episodic、reflection 用自写的 prompt 生成，结果也写入 mem0。记录统一存放在 mem0 的 pgvector 集合（同一个 Aurora）里，检索用向量相似度 |
| 抽取调度 | 自研 worker，异步执行抽取：短时间内的连续事件合并成一次抽取，失败自动重试。任务用 `SKIP LOCKED` 认领，多个副本不会同时领到同一个任务；处于 `RUNNING` 超过 15 分钟的任务会被重新排队，所以特别慢的任务可能再执行一次 |
| 客户端 | `agentcore-cn`（Python），只改写 Memory 操作的地址 |
| 模型 | chat 和 embedding 都通过 OpenAI 兼容端点调用，端点由你自选 |

mem0 的版本锁定为 `mem0ai==2.2.1`，遥测已关闭。升级 mem0 的步骤见 [设计说明 · 依赖与升级](docs/design.html#deps)；详细的设计和与常见方案的对比见 [设计说明](docs/design.html#overview)。

## 兼容性

服务在线协议层面实现了 Amazon Bedrock AgentCore Memory API（路径、字段、状态码、错误类型、ID 格式一致），官方 SDK 不用改就能调用。

| 方面 | 支持情况 |
|---|---|
| 控制面（5） | CreateMemory、GetMemory、UpdateMemory、DeleteMemory、ListMemories |
| 数据面（16） | CreateEvent、GetEvent、ListEvents、DeleteEvent、ListSessions、ListActors、RetrieveMemoryRecords、ListMemoryRecords、GetMemoryRecord、DeleteMemoryRecord、BatchCreateMemoryRecords、BatchUpdateMemoryRecords、BatchDeleteMemoryRecords、StartMemoryExtractionJob、ListMemoryExtractionJobs、IngestData |
| 策略 | semantic、userPreference、summary、episodic（含 reflection）、custom override；self-managed 策略只保存配置、不执行 |

与原生服务的已知差异：

- 不提供 tag API（TagResource、UntagResource、ListTagsForResource）；CreateMemory 的 `tags` 只保存。
- 不评估 IAM 策略：用调用方的 IAM 角色（预签名 STS GetCallerIdentity）识别身份，按角色 ARN 允许列表放行；被放行的调用方可以访问所有 memory。不支持跨账号访问。
- 长期记录由你配置的模型和 prompt 生成（OpenAI 兼容端点），措辞和条数与原生不同；mem0 只做新增，可能出现近似重复；reflection 洞察比其他记录晚几分钟出现。
- `encryptionKeyArn`、`streamDeliveryResources` 只保存、不生效（Aurora 使用 AWS 托管密钥；不做流式投递）。
- DeleteMemory 会随 memory 删除事件；长期记录尽力删除。
- ListMemoryRecords 使用偏移分页（每个范围最多 `MEMORY_LIST_SCAN_LIMIT` 条内顺序稳定）。

详见 [设计说明 · 限制与注意事项](docs/design.html#gap)。

## 文档

打开 `docs/` 下的 HTML（单文件，离线可读）：

| 文档 | 内容 |
|---|---|
| [`docs/design.html`](docs/design.html) | 设计说明：架构、各组件如何工作、可观察的行为、限制与注意事项 |
| [`docs/deploy.html`](docs/deploy.html) | 部署手册：前置条件、部署步骤、验证、验收、运维排障 |
| [`docs/guidance.html`](docs/guidance.html) | 开发指南：接入方式、评判标准、API 接口、客服 agent 示例（可逐步重现） |

## 目录

```
components/memory/      Memory 服务（API + 抽取 worker，FastAPI + mem0 + Aurora PostgreSQL/pgvector）及单元测试
sdk/                    agentcore-cn：Python 客户端路由（botocore 钩子，只改写 Memory 操作）
infra/                  CDK（TypeScript，aws-cn 分区）：build / foundation / memory 三个栈
scripts/build-images.sh 在中国区 CodeBuild 构建并推送镜像（本机不需要 Docker）
examples/memory-cs-agent/   客服 agent 示例（AgentCore Runtime，VPC 模式）及创建 Memory / Runtime 的脚本
examples/memory-hands-on/   辅助脚本：创建 Memory、本地对话、查看记录、调用 Runtime
tests/live/             线上验证脚本（Runtime 测试床、策略与过期探针）
```

## 快速开始

1. 按 [部署手册](docs/deploy.html) 部署 build / foundation / memory 栈（模型端点需能从 VPC 访问）。
2. 按 [开发指南 · Sample](docs/guidance.html#sample) 构建示例 agent、创建 Memory 和 Runtime，完成五项验收。

请用 git 获取本仓库（或连同 `.git` 目录一起拷贝）：`scripts/build-images.sh` 用 `git ls-files` 打包源码。

## 本地测试（不需要 AWS）

```bash
(cd components/memory && pip install -e ../../sdk -e '.[test]' && pytest -q)   # 内嵌 PostgreSQL + pgvector
(cd sdk && pip install -e '.[test]' && pytest -q)
cd infra && npm ci && npm test
```

## 安全

内网 ALB 请按 TLS 部署：传 `-c memoryCertificateArn=<ACM 证书> -c memoryDomainName=<证书中的域名>`，栈只建 HTTPS 443 监听，并为该域名建私有托管区，`AGENTCORE_CN_MEMORY_ENDPOINT` 填 `https://<域名>`。中国区证书需导入 ACM 或由 AWS Private CA 签发，私有 CA 由调用方通过 `AWS_CA_BUNDLE` 信任，见 [docs/deploy.html](docs/deploy.html#tls)。只有显式传 `-c allowPlainHttp=true` 时 ALB 才会在 **VPC 内使用明文 HTTP**（Memory 内容和预签名 STS 身份头不加密），只用于验证；既没有证书也没有这个参数时 synth 直接报错。调用方允许列表（`-c memoryAllowedPrincipals`）是必填项，默认拒绝，不在列表里的调用方得到 403。调用方角色 ARN 的允许列表尽量小，不要把请求头写进日志。

安全问题的报告方式详见 [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications)。

## 许可证

本项目采用 MIT-0 许可证，详见 [LICENSE](LICENSE) 文件。
