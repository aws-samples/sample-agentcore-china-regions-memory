# 示例：LangGraph + AgentCore Memory（`langgraph-checkpoint-aws`）

用 LangGraph 官方的 AgentCore Memory 集成 [`langgraph-checkpoint-aws`](https://github.com/langchain-ai/langchain-aws/tree/main/libs/langgraph-checkpoint-aws)
写的最小 agent，**Memory 相关代码与 global 区写法一致**，中国区只多装 `agentcore-cn`（`sdk/`）并设置 `AGENTCORE_CN_MEMORY_ENDPOINT`。

| 部分 | 实现 |
|---|---|
| 短期记忆 | `AgentCoreMemorySaver`：LangGraph checkpoint 存为 Memory 的 blob 事件，按 `thread_id`（= sessionId）和 `actor_id`（= actorId）隔离 |
| 长期记忆 | `AgentCoreMemoryStore`：每轮对话 `store.put((actor, thread), ...)` 写成 conversational 事件，由 Memory 的 semantic / userPreference 策略抽取；回答前 `store.search(("users", actor), query=...)` 检索 `/users/<actor>` 下的记录注入系统提示 |
| 模型 | `ChatOpenAI` 指向 OpenAI 兼容端点；API key 从 Secrets Manager 读取（JSON 键 `LLM_API_KEY`），不写在代码或环境变量里 |

## 运行

需要在能访问 `MemoryEndpoint` 的 VPC 内运行（例如部署手册里的验收主机），Python ≥ 3.11，运行角色在 `memoryAllowedPrincipals` 里、有
`execute-api:Invoke`（见 [部署手册](../../docs/deploy-zh.html)），并能读取 `MODEL_SECRET_NAME` 指向的 secret（验收主机的角色已具备）。
在验收主机上，先按开发指南的方式 B 建好 Python 3.12 venv，在 venv 里执行（主机经 NAT 访问 pypi.org 较慢时加 `-i https://mirrors.aliyun.com/pypi/simple/`）：

```bash
pip install -r requirements.txt ../../sdk
export AWS_REGION=cn-northwest-1 AGENTCORE_CN_MEMORY_ENDPOINT=<MemoryEndpoint>
export MODEL_BASE_URL=<模型端点> MODEL_ID=<chat-model> MODEL_SECRET_NAME=<secret 名>
export MEMORY_ID=$(python create_memory.py)          # 可重复执行：同名 memory 已存在时复用

python agent.py chat    --actor alice --thread t1 "我叫 Alice，对坚果过敏，平时喝燕麦奶拿铁"
python agent.py chat    --actor alice --thread t1 "我刚才说我对什么过敏？"     # 新进程，从 checkpoint 恢复
python agent.py recall  --actor alice "饮食" --show-memory                    # 约 1 分钟后：抽取出的长期记录
python agent.py chat    --actor alice --thread t2 "推荐一杯咖啡"              # 新 thread，靠长期记忆
python agent.py history --actor alice --thread t1                             # checkpoint 列表（新的在前）
python agent.py chat    --actor alice --thread t1 --checkpoint <id> "..."     # 从较早的 checkpoint 继续（分叉）
python agent.py forget  --actor alice --thread t1                             # 删除该 thread 的全部事件
```

输出可能含终端用户数据（本示例是虚构数据），不要写进共享日志：`chat` 打印 agent 的回复，回复可能用到召回的记忆；`recall`、`history` 默认只打印分数、namespace、checkpoint ID 和条数，加 `--show-memory` 才打印记录内容和消息文本。

输出含终端用户数据（本示例是虚构数据），不要转发到共享日志。

## 实测（cn-northwest-1，验收主机）

依赖版本见 `requirements.txt`（均取自 `mirrors.aliyun.com`；实测时 boto3 为 1.44.14，与仓库其余部分统一为 1.44.3 后离线回归测试通过），chat 模型经 OpenAI 兼容端点调用。`langgraph-checkpoint-aws` 未做任何修改：

| 场景 | 结果 |
|---|---|
| 同一 thread 多轮，第二轮在新进程中 | 从 checkpoint 恢复完整对话，记得“坚果过敏、燕麦奶拿铁” |
| 长期记忆 | `store.put` 写入的对话约 1 分钟内抽取为 `/users/alice/facts`、`/users/alice/preferences` 记录；新 thread 推荐咖啡时避开坚果 |
| 另一个 actor | 检索为空；用同一个 thread id 也看不到 alice 的 checkpoint |
| `get_state_history` / 从较早 checkpoint 继续 | 列出全部 checkpoint；分叉后只带分叉点之前的消息 |
| `delete_thread` | 删除该 (actor, thread) 的全部事件，其他 thread 和长期记录不受影响 |
| `checkpoint_format="snapshot"`（库标注为实验性）、`ListEvents` 分页（`max_results=2`）、`store.get` | 均正常（`agent.py` 没有暴露这些参数，用 `components/memory/tests/test_langgraph.py` 复现） |

Memory API 调用全部成功（CreateEvent、ListEvents 含 metadata 过滤与分页、DeleteEvent、ListSessions、RetrieveMemoryRecords
（`namespacePath`）、GetMemoryRecord、CreateMemory / GetMemory / ListMemories），服务端审计日志 0 个非 2xx。离线回归测试见
`components/memory/tests/test_langgraph.py`（装了 `langgraph-checkpoint-aws` 才运行）。

## 注意

以下由库的实现决定（见 `langgraph-checkpoint-aws` 1.3.0 源码），与 Memory 后端无关：

- `delete_thread` 删除 session 内**所有**事件，包括本示例 `store.put` 写在同一 (actor, thread) 下的对话事件；已抽取的长期记录保留；
- `AgentCoreMemoryStore` 不支持 `list_namespaces`（返回空）和 `put(..., None)` 删除；`search` 必须带 `query`；
- 每次 `invoke` 会写多个 checkpoint 事件，事件按 Memory 的 `eventExpiryDuration` 过期（`create_memory.py` 设为 7 天）。
