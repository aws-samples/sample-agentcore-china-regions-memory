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
Strands `AgentCoreMemorySessionManager`、LangGraph `langgraph-checkpoint-aws`（`AgentCoreMemorySaver` / `AgentCoreMemoryStore`，见 [`examples/memory-langgraph`](../examples/memory-langgraph)）、直接调用 boto3。其他基于 boto3 的封装（如 `strands_tools.agent_core_memory`）理论上同样适用，但未实测。

## 使用

```bash
pip install <repo>/sdk              # 尚未发布到 PyPI：从源码安装，或把 sdk/ 构建成 wheel 放进 agent 镜像
export AGENTCORE_CN_MEMORY_ENDPOINT=https://<rest-api-id>-<vpce-id>.execute-api.<region>.amazonaws.com.cn/prod   # memory 栈输出 MemoryEndpoint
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
| `AGENTCORE_CN_MEMORY_ENDPOINT` | 自建 Memory 服务地址（可带路径前缀，部署后是带 stage `/prod` 的 `MemoryEndpoint`）。未设置时不做任何路由 |
| `AGENTCORE_CN_AUTOLOAD` | 设为 `false` 可关闭 `.pth` 自动加载 |

## 认证

自建服务部署在私有 API Gateway REST API 后面，所有方法用 `AWS_IAM` 授权。SDK 对被改写的 Memory 请求做两件事：

- 把签名服务名改成 `execute-api`，botocore 随后用**调用方自己的凭证**（Runtime 里是执行角色）做 SigV4 签名，由 API Gateway 验签并评估 IAM（API 资源策略；同账号已列出的角色由资源策略放行）。SDK 不加任何额外请求头或凭证；
- 路径里的 memory ARN 改成裸 memoryId（API Gateway 会解码 ARN 里编码过的 `/`）。

调用方需要：

- 角色 ARN 在部署参数 `memoryAllowedPrincipals` 里（写进 API 资源策略）；IAM 用户也可以，列表里写 `arn:aws-cn:iam::<account-id>:user/<name>`；
- 建议身份策略也允许 `execute-api:Invoke`，资源为 `<MemoryApiArn>/prod/*/*`（`MemoryApiArn` 是 memory 栈输出；跨账号调用时必须有）；
- client 的区域与 API 所在区域一致（SigV4 签名范围包含区域）；
- 在部署 VPC 内调用（私有 API 只能经该 VPC 的 `execute-api` 接口终端节点访问）。

## 限制

- 只拦截 botocore（Python）。TypeScript SDK / 其他语言需要自行把 Memory 调用指向自建服务，并按 `execute-api` 做 SigV4 签名。
- 在 `install()` 之前**已经创建**的 boto3 client 不会被拦截（`.pth` 自动加载时不存在此问题）。
- Memory 服务的网络需要对 Runtime 可达：Runtime 使用 VPC 网络模式，放在 Memory 部署 VPC 的私有子网，安全组允许出站 443。


## 测试

```bash
pip install -e '.[test]'
pytest -q tests
```
