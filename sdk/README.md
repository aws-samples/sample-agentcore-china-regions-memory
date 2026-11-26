# agentcore-cn（胶水 SDK）

让**不改一行代码**的 AgentCore 应用在中国区使用自建的 Memory 服务（[`components/memory`](../components/memory)）。

## 为什么需要它

中国区 AgentCore 提供 Runtime / Identity / Gateway / Code Interpreter / Browser / Observability，但**没有 Memory**。
Memory 与这些能力共用同一个 boto3 服务 `bedrock-agentcore`（数据面）和 `bedrock-agentcore-control`（控制面），
所以不能用 `AWS_ENDPOINT_URL_BEDROCK_AGENTCORE` 整体改 endpoint——那会把 Identity、Code Interpreter 等原生调用一起劫持。

`agentcore-cn` 在 botocore 的 `before-sign` 事件上挂钩，**只把 Memory 相关操作**改写到自建服务，其余操作原样发往中国区原生 AgentCore：

| 服务 | 被改写的操作 |
|---|---|
| `bedrock-agentcore` | CreateEvent, GetEvent, DeleteEvent, ListEvents, ListSessions, ListActors, RetrieveMemoryRecords, ListMemoryRecords, GetMemoryRecord, DeleteMemoryRecord, BatchCreate/Update/DeleteMemoryRecords, StartMemoryExtractionJob, ListMemoryExtractionJobs, IngestData（共 16 个） |
| `bedrock-agentcore-control` | CreateMemory, GetMemory, UpdateMemory, DeleteMemory, ListMemories（共 5 个） |

因为挂在 botocore 层，基于 boto3 的上层封装都会自动生效。已实测：`bedrock_agentcore.memory.MemoryClient`、`MemorySessionManager`、
Strands `AgentCoreMemorySessionManager`、直接调用 boto3。其他基于 boto3 的封装（如 `strands_tools.agent_core_memory`、LangGraph `langgraph-checkpoint-aws`）理论上同样适用，但未实测。

## 使用

```bash
pip install <repo>/sdk              # 尚未发布到 PyPI：从源码安装，或把 sdk/ 构建成 wheel 放进 agent 镜像
export AGENTCORE_CN_MEMORY_ENDPOINT=https://memory.agentcore.internal   # the MemoryEndpoint stack output
```

包里带了一个 `agentcore_cn.pth`，Python 启动时自动执行：**设置了 `AGENTCORE_CN_MEMORY_ENDPOINT` 才启用**，未设置则什么都不做。
因此 agent 代码无需改动，只需在 AgentCore Runtime 的环境变量里加上这一项。

也可以显式调用（例如 `.pth` 被禁用的环境）：

```python
import agentcore_cn
agentcore_cn.install()
```

| 环境变量 | 说明 |
|---|---|
| `AGENTCORE_CN_MEMORY_ENDPOINT` | 自建 Memory 服务地址（可带路径前缀）。未设置时不做任何路由 |
| `AGENTCORE_CN_AUTOLOAD` | 设为 `false` 可关闭 `.pth` 自动加载 |

## 认证

自建服务无法验证发给 `bedrock-agentcore` 的 SigV4 签名，所以 SDK 会用**同一套凭证**额外预签名一个
`sts:GetCallerIdentity` 请求（区域化端点，中国区为 `sts.<region>.amazonaws.com.cn`），放在请求头 `X-AgentCore-CN-Identity` 中；
服务端拿它调用 STS 得到调用方 IAM ARN，再按允许列表授权（与 HashiCorp Vault AWS auth 的做法相同）。

- `GetCallerIdentity` 不需要任何 IAM 权限，Runtime 执行角色无需新增策略。
- 预签名 URL 有效期 900 秒，SDK 缓存 10 分钟后重新生成。
- 访问控制在服务端用 `MEMORY_ALLOWED_PRINCIPALS` 配置（见 memory 服务 README）。

## 限制

- 只拦截 botocore（Python）。TypeScript SDK / 其他语言需要自行把 Memory 调用指向自建服务。
- 在 `install()` 之前**已经创建**的 boto3 client 不会被拦截（`.pth` 自动加载时不存在此问题）。
- Memory 服务的网络需要对 Runtime 可达：Runtime 使用 VPC 网络模式，Memory 服务放在同一 VPC 的内网 ALB 后面。


## 测试

```bash
pip install -e '.[test]'
pytest -q tests
```
