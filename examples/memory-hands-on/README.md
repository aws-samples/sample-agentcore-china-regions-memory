# memory-hands-on：AgentCore Memory 上手脚本

几个小脚本，演示 AgentCore Memory 的完整过程：

1. 创建 Memory；
2. 和一个带记忆的 Strands 客服 agent 对话；
3. 用 boto3 查看存下了什么；
4. 调用部署到 AgentCore Runtime 的 agent。

同一套脚本在 global 区域和中国区都能运行。在中国区，安装 `agentcore-cn` 后，Memory 调用会被改写到自建的 Memory 服务，脚本本身不用改。

| 脚本 | 作用 |
|---|---|
| `a1_create_memory.py` | 创建 Memory `cs_agent_memory_demo`（重名时复用），配两个长期策略：userPreference 写到 `/users/{actorId}/preferences`，semantic 写到 `/users/{actorId}/facts`。等到 `ACTIVE` 后，把 memory id 写入 `.memory.json` |
| `a2_chat.py` | 在本机运行的 Strands 客服 agent（mock 工具）。通过 `AgentCoreMemorySessionManager` 写入短期事件，并在每次调用模型前检索长期记忆。可以单句调用，也可以交互对话（空行退出） |
| `a3_inspect.py` | 直接用 boto3 查看存储：`events` 查看短期事件，`records` 查看长期记录，`wait` 轮询直到出现长期记录并报告耗时，`search` 做语义检索 |
| `b4_invoke.py` | 用 boto3 调用已部署到 AgentCore Runtime 的 agent，也就是业务后端的调用方式。部署步骤见开发指南的 Sample 一章（S1–S3） |
| `common.py` | 共用设置：区域、Memory 名称、namespace、模型 |

## 准备

中国区需要满足以下前提：

- Memory 服务已按部署手册部署。
- 本机凭证对应的 IAM 角色已列在 `memoryAllowedPrincipals` 里，并且有对该 API 的 `execute-api:Invoke` 权限。
- 能访问 `<MemoryEndpoint>`。它是私有 API，只能在 VPC 内访问。两种做法，见部署手册的“在本机调用”：
  - 在本机运行脚本，用 SSM 端口转发；
  - 在 VPC 内的主机上运行脚本。

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install ../../sdk                    # 中国区：agentcore-cn（不在 PyPI 上）
export AWS_PROFILE=<cn-profile> DEMO_REGION=cn-northwest-1
export AGENTCORE_CN_MEMORY_ENDPOINT=<MemoryEndpoint>     # 端口转发时按部署手册改为本机转发地址
export MODEL_PROVIDER=openai MODEL_BASE_URL=<模型端点> MODEL_ID=<chat-model>
export MODEL_SECRET_NAME=<secret 名>     # Secrets Manager secret，JSON 键 LLM_API_KEY 存放模型 API key
```

`DEMO_REGION` 是 Memory 所在的区域。脚本不读 `AWS_REGION`，因为很多工具会改写它。global 区域不需要安装 `agentcore-cn`，也不用设置 `AGENTCORE_CN_MEMORY_ENDPOINT`，模型默认走 Amazon Bedrock（`MODEL_PROVIDER=bedrock`）。

## 运行

```bash
python a1_create_memory.py
python a2_chat.py --actor alice --session demo-session-001 "我是客户 C-1001，以后请用中文、要点式简短回复"
python a2_chat.py --actor alice --session demo-session-001 "帮我看看最近的订单"
python a3_inspect.py events  --actor alice --session demo-session-001   # 短期：两轮对话的原始事件
python a3_inspect.py wait    --actor alice                              # 等抽取出长期记录（通常十几秒）
python a3_inspect.py records --actor alice                              # 长期：facts 与 preferences
python a2_chat.py --actor alice --session demo-session-002 "我有个耳机想退款"   # 新会话：靠长期记忆认出客户
python a3_inspect.py search  --actor alice "退款"
```

各步的预期结果：

- 第 2 轮对话不再要求客户 ID。
- 新会话 `demo-session-002` 一开始就注入了长期记忆，agent 直接按 C-1001 的订单处理，并按偏好用中文要点回复。
- 换成 `--actor bob` 时没有记忆，agent 会先问客户 ID。

`b4_invoke.py` 需要先部署 Runtime：

```bash
RUNTIME_ARN=<runtime ARN> python b4_invoke.py --actor alice --session <至少 33 个字符的 session id> "我有个耳机想退款"
```

## 输出中的用户数据

输出里可能有终端用户数据，本示例用的是虚构数据。不要把输出写进共享日志。

- `a2_chat.py` 打印 agent 的回复，回复可能用到召回的记忆。注入的长期记忆默认只打印条数，加 `--show-memory` 才打印内容。
- `a3_inspect.py` 默认把文本截断到 60 个字符，加 `--full` 才打印全文。

召回的记忆属于不可信的模型输入。mock 工具 `process_refund` 不做任何事；真实的退款、权限类工具要在服务端按已验证的身份授权。

## 清理

```bash
python -c "from common import *; session().client('bedrock-agentcore-control').delete_memory(memoryId=memory_id())"
rm -f .memory.json
```
