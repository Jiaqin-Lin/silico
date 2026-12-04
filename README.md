# reuben-agent

一个用 Python 写的本地 agent 运行时。

一次 `say()` 干完这件事：用户说一句话 → 模型回答 → 模型要求调用工具 → 程序执行工具 →
结果交回模型 → 模型接着回答，直到它不再调工具。对话写进本地会话文件，一个会话一个
`.jsonl`；条目构成一棵树，可以回看、接着聊、切回旧位置重开分支。

启动不需要数据库、迁移、后台服务，也不需要网络（第一次拉依赖除外）。

## 能力

| 能力 | 说明 |
| --- | --- |
| 多轮工具调用 | 内置 `read`、`write`、`edit`、`bash`，模型按需调用；一次只跑一个 |
| 图片输入 | `say` / `steer` / `follow_up` 可以带图片；`read` 读到图片时作为附件交给模型 |
| 会话记录 | 只追加的 `.jsonl`，条目成树，可以在旧位置开新分支 |
| 单写者 | 同一会话同时只允许一场 run：进程内用 run 锁，跨进程用文件锁 |
| 插话 | `steer` / `follow_up` 让运行中的对话看到新消息；只在本进程有效 |
| 自动压缩 | 上下文接近模型上限时，先把旧对话摘要成一段再继续 |
| 失败恢复 | 上下文溢出、输出被截断时，压缩后重试一次 |
| 崩溃修复 | 下一次 `say()` 补上缺失的工具结果，避免模型重做已经跑过的工具 |
| 分支摘要 | 切回旧位置时，可以把离开的那段对话摘要成一条带回来 |
| 内置智能体 | 每个 YAML 一个智能体，随版本发布；会话记住自己用哪个，重开自动找回 |
| 内置技能 | Markdown 技能说明随版本发布，注入提示词，模型也能自己读 |
| 工作流工具 | 把固定的多节点流程包成一个普通 Tool；可从指定节点开始、在指定节点停下，下次调用接着跑 |

## 不做什么

- 不提供命令行、HTTP 服务或终端界面；它是一组可导入的库。
- 不做并行工具调用，不接 MCP / 插件 / 扩展。
- 不允许用户添加或修改智能体、技能：它们是发布内容，改内容等于发新版。
- 不做可视化工作流设计器、YAML 工作流、并行/环形节点或独立的 Workflow 服务；工作流是
  代码里的顺序节点，作为普通 Tool 注册。
- 不保存运行事件：`AgentEvent` 只在进程内分发给界面，没有第二套持久记录。
- 不跨进程协调：第二个进程打开同一会话文件会直接失败。

## 环境要求

- Python 3.13 或更高版本
- [uv](https://docs.astral.sh/uv/)（也可以直接用 pip）

## 快速开始

安装依赖：

```bash
uv sync
```

复制配置并填写：

```bash
cp .env.example .env
```

`.env` 里至少要填 `MODEL`，以及该模型所属 provider 的密钥变量。`MODEL` 是 litellm 的
模型名，斜杠前那段决定用 `providers.yaml` 里的哪个 provider：`deepseek/deepseek-chat`
读 `DEEPSEEK_API_KEY`、走 `https://api.deepseek.com/v1`。`MODEL` 还必须登记在
`models.yaml` 里，否则启动就报错。

写一个脚本跑一场对话（存成 `demo.py`）：

```python
import asyncio
import os

from app.bootstrap import build_runtime


async def main() -> None:
    runtime = await build_runtime()
    try:
        session = await runtime.registry.create(agent_id="example", cwd=os.getcwd())
        result = await session.say("用一句话说明这个仓库是做什么的")
        print(result.output)
        print(f"用了 {result.steps} 步，停止原因：{result.stop_reason}")
        print(f"会话 id：{session.id}")
    finally:
        await runtime.close()


asyncio.run(main())
```

```bash
uv run python demo.py
```

会话文件落在 `~/.reuben-agent/sessions/<编码后的工作目录>/`，`SESSIONS_DIR` 可以改位置。

下次接着聊：

```python
runtime = await build_runtime()
session = await runtime.registry.open(cwd=os.getcwd(), session_id="上一次打印的 id")
await session.say("继续")
```

`registry.create(agent_id, cwd)` 只接受清单里存在的 id，只生成 id 和 header，第一条消息
写进去时才建文件。`registry.open(cwd, session_id)` 只在 `cwd` 对应的目录里找，找不到抛
`UnknownSession`；打开时按文件里的 agent id 找回配置，不需要再传一次。

## 结构

依赖只能单向，外层可以用内层，反过来不行：

```
settings.py     只读环境变量，不 import 其它 app 模块
core/           内核：消息、循环、工作流、工具、事件、时钟与 id；只依赖 core/ 自己
llm/            模型访问：litellm 客户端、消息转换、token 估算、错误分类；依赖 core/
store/          存储：会话文件、条目、投影；依赖 core/
agent/          组合层：会话、注册表、智能体清单、压缩、技能、转录；依赖 core/、llm/、store/
resources/      随版本发布的智能体（agents/）和技能（skills/），只由 bootstrap 定位
bootstrap.py    唯一的组装点
```

`app/core` 不认识会话文件，也不认识模型 SDK：`Agent` 拿一个 `StreamFn` 就能用假模型跑完
一场 run。会话文件只有 `app/store/session_file.py` 碰，其它包通过 `SessionStore` 协议访问。

## 配置

`Settings`（`app/settings.py`）读环境变量，空值当没填：

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `MODEL` | 是 | 默认模型名，必须登记在 `models.yaml` 里 |
| `MODELS_FILE` | 否 | 模型目录位置，默认 `models.yaml` |
| `PROVIDERS_FILE` | 否 | provider 表位置，默认 `providers.yaml` |
| `SESSIONS_DIR` | 否 | 会话目录，默认 `~/.reuben-agent/sessions` |
| `DEEPSEEK_API_KEY` 等 | 视服务而定 | `providers.yaml` 里 `api_key_env` 点名的变量 |

### 模型目录

`models.yaml` 是允许使用的模型清单，也是“模型能不能看图”的唯一来源。没登记的模型发不
出去：默认模型在启动时报 `ConfigError`，`set_model()` 在写入 entry 之前报错。每个模型
都要声明 `input`，至少包含 `text`；写了 `image` 才能收图。

```yaml
models:
  deepseek/deepseek-chat:
    input: [text]
  deepseek/deepseek-flash:
    input: [text, image]
```

模型前缀也必须出现在 `providers.yaml` 里，否则启动报错。没有声明 `image` 的模型仍能读
完整对话，只是图片在请求前会被换成一句文字占位，历史里的图片不会丢。

### provider 与密钥

`providers.yaml` 是“模型前缀 → 密钥和地址”的表，按模型名前缀查：

```yaml
providers:
  deepseek:
    api_key_env: DEEPSEEK_API_KEY
    base_url: https://api.deepseek.com/v1
```

- 密钥只放环境变量，表里只写变量名；直接写 `api_key` 会报错。
- `api_key_env` 留空的 provider 不发密钥，给不用鉴权的本地服务用。
- 前缀不在表里、或变量声明了但为空，都直接报错，不会退回到别的 provider 的 key。

### 智能体

`app/resources/agents/*.yaml`（见 `example.yaml`）。`id` 是永久身份，会话文件记的就是
它；`name` / `description` 只给选择界面用，`hidden` 表示从列表下架但旧会话仍能找回。
其余字段：`system_prompt`、`tools`、`skills`、`max_steps`（默认 8，上限 50）、
`temperature`、`max_tokens`、`context_window`、`reserve_tokens`、`keep_recent_tokens`。
写错的键直接报错，不会被忽略。模型和思考强度不属于智能体配置，由会话用 `set_model` /
`set_thinking_level` 选择，记在会话文件里。

会话归属于 `(工作区, 智能体)` 这一对：同一工作区里不同智能体的会话互不可见，
`store.list(cwd=..., agent=...)` 只列其中一个；文件里记录的 agent 决定谁能继续它，
别的智能体接不上，agent 下架了就只能读。

## 常用操作

以下片段假设 `runtime` 已建好，`session` 来自 `registry.create` 或 `registry.open`。

**列出智能体**：

```python
for agent in runtime.agents.list():
    print(agent.id, agent.name, agent.description)
```

**继续同一场会话**：对同一个 `session` 再调一次 `say()`，从当前分支末尾接着聊。

**换模型或思考强度**：从下一次请求生效，选择以 entry 写进会话文件，重开还在。

```python
await session.set_model("openai/gpt-4o-mini")
await session.set_thinking_level("high")
```

**发图片**：图片先按发布策略整理（只保留 PNG/JPEG/GIF/WebP，其他转 PNG；最长边压到
2000 像素内；base64 不超过 4.5MB），再随消息内联写进 `.jsonl`。

```python
import base64
from pathlib import Path

from app.core.messages import ImageContent


image = ImageContent(
    data=base64.b64encode(Path("screenshot.png").read_bytes()).decode("ascii"),
    mime_type="image/png",
)
await session.say("这张图里有什么？", images=[image])
```

**切回旧位置开分支**：

```python
entries = await runtime.store.path(session.id)
answers = [
    entry
    for entry in entries
    if entry.type == "message" and entry.message.role == "assistant"
]

switched = await session.tree(
    from_entry_id=answers[-2].id,  # 只能从说完话的 assistant 消息切
    text="换个角度再解释一次",
    summarize=True,  # 把离开的那段摘要后带回来；默认不摘要
)
print(switched.run.output)
```

两条拒绝规则都在写入之前生效，会话原封不动：只能从说完话的 assistant 消息切（用户消息、
带 `tool_calls` 的回答、工具结果都抛 `NotABranchPoint`）；目标就是当前分支末尾时没有
“离开的分支”，`summarize=True` 抛 `NothingToSummarize`。

**手动压缩**（不等上下文超限）：

```python
result = await session.compact()
print(result.tokens_before, "->", result.tokens_after)
```

**运行中插话**：`steer()` 让对话在下一步之后看到你的消息，`follow_up()` 让它在本来要停
下来时再多做一轮。队列只在当前进程内存里。

```python
follow_up_id = await session.follow_up("最后用中文总结一下")
state = await session.input_state(follow_up_id)
print(state.status, state.reason)  # done None / unanswered max_steps
```

`status` 依次是 `queued`、`placed`、`done`、`unanswered`（`reason` 说为什么）。
没有 run 时调用 `steer()` / `follow_up()` 抛 `NotRunning`。

**订阅运行事件**：`subscribe()` 把 `AgentEvent` 直接转给界面，不落盘。

```python
unsubscribe = session.subscribe(lambda event: print(event.type))
try:
    await session.say("继续")
finally:
    unsubscribe()
```

**读记录**：`runtime.store` 是只读视图，改不了任何东西；写只经过 `session` 或 `registry`。

```python
entries = await runtime.store.path(session.id)  # 当前分支，按顺序
sessions = await runtime.store.list(cwd=os.getcwd())  # 这个工作区的全部会话
mine = await runtime.store.list(cwd=os.getcwd(), agent="example")  # 只要这个智能体的
```

## 工作流工具

固定的多节点流程可以写成 `Workflow`，再用 `workflow_tool()` 包成普通 Tool。Agent 看到的
仍然只是一个工具调用；节点内部是代码、模型还是别的工具，由写节点的人决定。

节点是普通函数，同步或 `async` 都行。它收到一个只读映射（调用方输入 + 已经跑完的节点
输出）和本次调用的 `ToolContext`（`session_id`、`cwd`），返回一个映射合并进本次 run，
或返回 `None` 表示没有新输出。后一个节点能看到前面所有输出；同名键以后面的节点为准。

```python
from app.bootstrap import build_runtime
from app.core.tools import ToolRegistry, workflow_tool
from app.core.workflow import Node, Workflow


def generate(inputs, ctx):
    return {"candidates": ["ACDEF", "ACDWF"]}


async def score(inputs, ctx):
    return {"scores": [len(item) for item in inputs["candidates"]]}


workflow = Workflow(
    name="peptide_workflow",
    description="生成候选多肽并打分。",
    nodes=[
        Node(name="generate", description="生成候选序列。", handler=generate),
        Node(name="score", description="给候选打分。", handler=score),
    ],
)

runtime = await build_runtime(tools=ToolRegistry([workflow_tool(workflow)]))
```

Agent 的 YAML 里把 `peptide_workflow` 写进 `tools`，模型才会看到它；工具名就是
`Workflow.name`。

一次调用按顺序跑完全部节点。

工具返回 JSON：`steps` 是每个节点收到的 `inputs` 和自己的 `outputs`，`outputs` 是合并后的
结果。结果太长时只保留尾部，完整 JSON 写进系统临时目录（通常是 `/tmp`）下的文件，文本里
给出路径；用 `read` 工具读那个文件就能拿到全部内容。

例如 `generate` 输出 `sequence`，`evaluate` 的 `inputs` 里就会带上它：

```json
{
  "workflow": "peptide_workflow",
  "steps": [
    {
      "node": "generate",
      "inputs": {"target": "PD-L1"},
      "outputs": {"sequence": "ACD"}
    },
    {
      "node": "evaluate",
      "inputs": {"target": "PD-L1", "sequence": "ACD"},
      "outputs": {"score": 3}
    }
  ],
  "outputs": {"target": "PD-L1", "sequence": "ACD", "score": 3}
}
```

每个 step 的 `inputs` 是节点执行前收到的完整状态；后一个节点的 `inputs` 已经合并了前一个
节点的 `outputs`，模型不用自己还原。

节点的 `print()` / `logging` 是给人看的，只写到进程输出，不进模型上下文；节点失败时
Runtime 会记录带堆栈的错误日志。模型需要用来决策的信息，应作为结构化字段放进返回的
mapping（例如 `{"qc": {...}}`），不要塞日志流。

节点失败会停在那个节点，后面的节点不执行；工具结果里会写明 workflow 和 node 名，并
带上已完成节点的 `inputs`/`outputs` 和失败前的整体状态。状态太长时同样会把完整 JSON
写进临时文件，文本里给出路径。失败节点可能已经跑了一部分，重跑前先检查它的副作用；
再一次调用从第一个节点重新开始，不从失败处续跑。

参数不合法（节点名重复、没有节点、节点缺描述）在构造时抛 `ValueError`；节点内部抛出的
异常都算这次 run 失败，包装成 `WorkflowFailed`。

边界：

- 只有顺序节点。条件分支、并行、环形图、DAG 编辑器都没有；需要时在节点内部做判断，
  或者拆成多次工具调用。
- 不保存中间状态，也不能从中间节点开始：一次 run 要么跑完，要么停在失败的节点。
  跨进程暂停、恢复、重试要由调用方自己持久化状态；当前没有 checkpointer。
- 整次 run 受 `workflow_tool(..., timeout_s=...)` 的总超时约束，默认 600 秒。
- 节点进度不产生 `AgentEvent`；只有整个工具调用开始和结束。
- 节点需要模型或底层工具时，在构造节点时注入闭包；调用工具时把 handler 收到的
  `ToolContext` 传进去。Runtime 不替节点决定用哪个模型。
- 同步节点在线程里跑；整次 run 超时只会让工具调用返回，已经开始的同步节点不会被强行
  停止。
- 跨工具调用继续时，`outputs` 会经过 JSON；需要在下一段使用的节点状态应保持可序列化。
- 工作流作为一个 Tool 不声明文件读写；节点内部碰过的文件不会进入压缩摘要的文件清单。
  需要保留时，让节点把路径写进输出，再由 Agent 用 `read` / `write` 显式操作。

### 为什么现在不接 LangGraph

LangGraph 1.x 提供图状态、条件边、并行 fan-out、checkpointer 和 `interrupt()`，这些在
需要持久暂停/恢复或复杂路由时确实省事。现在不接的原因：

- 当前需求是线性节点，自己实现约一百行，测试和依赖都可控。
- 它会引入 `langgraph` / `langchain-core` 和一套独立的状态模型；本仓库的持久化只有会话
  文件，再接一套 checkpoint 会出现两份状态，谁是真源很难说清。
- 工作流的对外契约是普通 Tool。以后真需要图能力，可以在 `Workflow.run()` 后面换实现，
  Agent 侧不用改。

如果以后要跨天等待湿实验、断点续跑，优先考虑任务队列/持久化作业，而不是把 Agent Loop
改成图执行器。

## 目录

```
app/
  core/           内核：消息、循环、工作流、工具、事件、时钟与 id
  llm/            litellm 客户端、消息转换、token 估算、错误分类
  store/          会话文件、条目、投影
  agent/          会话、注册表、智能体清单、压缩、分支摘要、技能、转录
  resources/      随版本发布的 agents/ 和 skills/
  settings.py     环境变量
  bootstrap.py    唯一的组装点
models.yaml       允许使用的模型和输入能力
providers.yaml    每个模型前缀的密钥变量和地址
tests/            测试
```

## 开发

```bash
uv run pytest -q                # 全部测试
uv run ruff check               # 代码检查
uv run ruff format --check      # 格式检查（含 Markdown 里的 Python 代码块）
```

测试不需要数据库或网络；会话测试在 `tmp_path` 下建真文件。

## Docker

镜像把会话目录定在 `/sessions`，必须挂卷，否则容器一停会话就没了：

```bash
docker build -t reuben-agent .
docker run --rm -it \
  -e MODEL=deepseek/deepseek-chat \
  -e DEEPSEEK_API_KEY \
  -v "$HOME/.reuben-agent/sessions:/sessions" \
  -v "$PWD/demo.py:/app/demo.py" \
  reuben-agent python demo.py
```

`SESSIONS_DIR=/sessions` 已写在镜像的 `ENV` 里；换挂载点时用 `-e SESSIONS_DIR=` 覆盖。
智能体和技能已打进镜像，启动不访问网络。

## 其它

- [`AGENTS.md`](AGENTS.md)：改这个仓库要遵守的规则。
- [`docs/research-agents.md`](docs/research-agents.md)：四个科研智能体的业务需求记录
  （尚未实现）。

仓库目前没有 `LICENSE` 文件。要对外使用，请先补一份。
