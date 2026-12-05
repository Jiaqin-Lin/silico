# silico

面向科研的本地 agent 运行时。Python 写，一个进程，不要数据库、不要后台服务、不要网络
（第一次拉依赖除外）。

一场对话是这样走的：用户说话 → 模型回答 → 模型要求调工具 → 程序执行工具 → 结果交回模型
→ 模型接着答，直到它不再调工具。过程写进本地 `.jsonl`，条目构成一棵树，可以回看、接着
聊、从旧位置另开分支。

## 能力

- 模型接入：基于 LiteLLM 统一接入不同 Provider 提供的模型，通过 `models.yaml` 管理模型
  配置，通过 `providers.yaml` 管理 Provider 路由；桌面设置把 Provider Key 存在本机。
  支持在会话中切换模型和思考强度，切换记录会持久化到会话文件中。
- Agent Loop：支持标准的多轮工具调用流程。模型可以直接返回文本结束本轮，也可以发起 Tool
  调用，由 Runtime 执行并将结果返回模型，继续后续推理。工具串行执行，一次只跑一个。
- Tool 系统：支持通过 Pydantic 定义 Tool 参数，并自动生成参数 Schema。目前提供 read、
  write、edit、bash 四个基础工具。工具执行失败会把错误信息返回模型，由模型决定后续处理
  方式；参数不合法按“拒绝了输入”处理。
- 工作流工具：固定的多节点流程写成 `Workflow`，用 `workflow_tool()` 包成普通 Tool，模型
  看到的仍然只是一次工具调用。节点是普通函数，按顺序执行，前一个节点的输出合并进后一个
  节点的输入。每个 step 记录该节点收到的 `inputs` 和返回的 `outputs`，模型不用自己还原。
- Skill 系统：支持渐进式披露。Skill 以 Markdown 文件组织，通过 frontmatter 声明名称、
  描述和文件位置；系统提示词里只有这份目录，模型根据任务需要自己 `read` 全文，避免一次性
  加载过多领域知识。
- 智能体配置：一个 YAML 对应一个智能体，随版本发布。可配置系统提示词、tools 白名单、
  skills 白名单、最大工具调用步数（默认 8，上限 50）、temperature、单次输出最大 token 数、
  上下文窗口大小、预留回复 token 数、压缩保留原文 token 数。模型和思考强度不在这里，由
  会话选择。
- 会话管理：会话与工作区绑定，每个会话一个 `.jsonl`，按工作区目录（CWD）组织和隔离。
  - 会话持久化：只追加的 JSONL，记录用户消息、模型回复、工具调用及工具执行结果。
  - 树形上下文：消息节点构成一棵树，通过叶子指针记录当前使用的对话分支。
  - 上下文分叉：把叶子指针移到某条已经说完的 Assistant 回复上，从那里继续对话，原有的
    分支不受影响。
  - 分支摘要：切分支时可以把离开的分支摘要后带入新分支，减少上下文重复，默认不启用。
  - 并发控制：同一会话跨进程只允许一个写入者，进程内同一会话同时只允许一个 Run。
  - 归属：会话属于 `(工作区, 智能体)` 这一对，同一工作区里不同智能体的会话互不可见。
- 上下文管理：主动压缩在每次请求前检查用量，超过阈值就把较早的对话摘要掉；被动压缩在模型
  报上下文溢出或符合条件的输出截断时触发，压缩后重试一次。支持手动 `compact()`。压缩时
  尽量保留近期对话和操作过的文件清单。
- 插话机制：`steer()` 让运行中的对话在下一步之后看到新消息，`follow_up()` 让本来要停下来
  的 Run 再走一轮。队列只在当前进程内存里，没有 Run 时调用抛 `NotRunning`。
- 多模态输入：图片先做格式转换、尺寸压缩和大小限制（只留 PNG/JPEG/GIF/WebP，最长边压到
  2000 像素内，base64 不超过 4.5MB），再内联写进会话文件。模型不支持图片时，请求前换成
  一行文字占位，历史里的图片不丢。`read` 读到本地图片时作为附件交给模型。
- 运行状态与事件：运行过程产生带类型的事件流（`AgentEvent`），外部通过 `subscribe()`
  订阅，用于界面展示和测试。事件不落盘，会话文件里只有 entry。
- 异常处理与恢复：工具失败、模型失败和基础设施失败分三层处理。工具调用中断后，下一次
  `say()` 会补上缺失的工具结果，避免进程异常退出后模型重做已经跑过的工具。

## 运行

需要 Python 3.13 或更高版本，以及 [uv](https://docs.astral.sh/uv/)（也可以直接用 pip）。

```bash
uv sync
uv run silico-ui
```

第一次打开会出现“还没有配置 API Key”，点右上角设置（或在对话侧栏点“API Key 设置”），
给要用的 Provider 填 Key 即可。Key 只写到本机 `~/.silico/provider-keys.json`，页面只显示掩码。

**没有任何环境变量。** 这个应用只有三样东西可配，各有明确的主人：

| 配置 | 谁改 | 在哪 |
|---|---|---|
| 允许哪些模型（含能不能看图） | 开发者 | `models.yaml` |
| Provider 前缀、是否需要 Key、请求地址 | 开发者 | `providers.yaml` |
| API Key | 用户 | 设置页 → `~/.silico/provider-keys.json` |

两个 YAML 文件跟着代码走，启动时从 `app/` 的上一级目录读（就是仓库根目录），和你从哪个
目录启动无关。默认模型是 `models.yaml` 里有 Key 的第一个；要在脚本里指定，传
`Settings(model="deepseek/deepseek-flash")`，不是设环境变量。

`models.yaml` 是允许使用的模型清单，也是“模型能不能看图”的唯一来源：

```yaml
models:
  deepseek/deepseek-v4-pro:
    input: [text]
  deepseek/deepseek-flash:
    input: [text, image]
```

`providers.yaml` 只声明前缀对应哪个 Provider、要不要 Key、请求发到哪个地址：

```yaml
providers:
  deepseek:
    base_url: https://api.deepseek.com/v1
  openai: {}
  anthropic: {}
```

前缀不在表里、或者需要 Key 但设置里没填，调用模型时才报错，不会退回到别的 Provider 的
key。Key 只来自 `~/.silico/provider-keys.json`。`requires_key: false` 的 Provider 不发密钥，
给不用鉴权的本地服务用。`base_url` 只在 litellm 不认识这个端点（自建、代理、本地服务）或者
要覆盖它的默认地址时写，OpenAI、Anthropic 这类 litellm 内置端点不用写。

## 桌面界面

不需要前端构建步骤。窗口是 pywebview，页面是 `app/ui/assets/` 下的原生 HTML/CSS/JS，
业务数据全部来自 `UiService` 的 JSON 快照；页面只轮询 `drain_events()`，不直接碰会话文件。
页面只加载本地脚本；pywebview 用 `new Function` 注入 JS API，所以 CSP 的 `script-src`
保留了 `'unsafe-eval'`，但仍然禁止 inline script、远程脚本和 CDN。

```bash
uv run silico-ui
```

启动后先选智能体，再选工作区：

- 工作区里的会话列在左侧，标题取首条用户消息；鼠标悬停时过长的标题会横向滚动。
- 输入框下面可以切模型和思考强度，选择从下一次请求生效。没配 Key 的 Provider 下的模型
  在菜单里置灰；当前模型没有 Key 时发送按钮不可用。
- 右上角设置（或侧栏“API Key 设置”）可以保存/清除每个 Provider 的 Key；保存后模型可用性
  立即刷新，当前会话模型不可用时会自动切到有 Key 的模型。
- 运行中可以按 Enter 插话（`steer`），按 `Cmd+Enter` 跟进（`follow_up`）。队列状态显示在输入框上方。
- 图片可以粘贴、拖入或点回形针，随消息一起写进会话文件。
- 输入 `/skill:` 可以搜索技能，上下键选择、Enter/Tab 确认；用户主动选的技能和被动的
  `read` 都会在消息里标出。
- 回复里的 Markdown 在 Python 侧渲染并消毒；远程图片只显示占位文字，不联网抓取。
- 右侧悬浮按钮打开 entry 抽屉；在说完的 AI 回复上点 `+` 可以分叉，离开的分支可以摘要后带入。
- 上下文圆环显示当前请求会占多少窗口；旁边的“压缩”按钮可以手动压缩，压缩过程也有进度条。

页面的本地存储写在 `~/.silico/ui`；会话文件在 `~/.silico/sessions`。API Key 单独存在
`~/.silico/provider-keys.json`，目录和文件权限只给当前用户。

## 跑一场对话

存成 `demo.py`：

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
        print(f"{result.steps} 步，停止原因：{result.stop_reason}")
        print(f"会话 id：{session.id}")
    finally:
        await runtime.close()


asyncio.run(main())
```

```bash
uv run python demo.py
```

会话写在 `~/.silico/sessions/<编码后的工作目录>/`。目录固定，只有自己写的脚本可以给
`build_runtime(sessions_dir=...)` 传别的路径（测试就是这么做的）。
`registry.create(agent_id, cwd)` 只接受清单里存在的 id，先给 id 和 header，第一条消息写进
去时才建文件。接着聊：

```python
session = await runtime.registry.open(cwd=os.getcwd(), session_id="上次打印的 id")
await session.say("继续")
```

`registry.open(cwd, session_id)` 只在该工作区的目录里找，找不到抛 `UnknownSession`；打开
时按文件里记的 agent id 找回配置，不需要再传一次。

## 常用操作

下面假设 `runtime` 已建好，`session` 来自 `registry.create` 或 `registry.open`。

切换模型或思考强度，从下一次请求生效，选择以 entry 写进会话文件，重开还在：

```python
await session.set_model("openai/gpt-4o-mini")
await session.set_thinking_level("high")
```

发图片：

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

切回旧位置另开分支：

```python
entries = await runtime.store.path(session.id)
answers = [e for e in entries if e.type == "message" and e.message.role == "assistant"]

switched = await session.tree(
    from_entry_id=answers[-2].id,  # 只能从说完话的 assistant 消息切
    text="换个角度再解释一次",
    summarize=True,  # 把离开的那段摘要后带回来，默认不摘要
)
print(switched.run.output)
```

两条拒绝规则都在写入之前生效，会话原封不动：用户消息、带 `tool_calls` 的回答和工具结果都
不是分叉点（抛 `NotABranchPoint`）；目标就是当前分支末尾时没有“离开的分支”，
`summarize=True` 抛 `NothingToSummarize`。

手动压缩，不等上下文超限：

```python
result = await session.compact()
print(result.tokens_before, "->", result.tokens_after)
```

运行中插话，`status` 依次是 `queued`、`placed`、`done`、`unanswered`，`reason` 说明为
什么结束（例如 `max_steps`）：

```python
follow_up_id = await session.follow_up("最后用中文总结一下")
state = await session.input_state(follow_up_id)
print(state.status, state.reason)
```

订阅运行事件，`unsubscribe()` 之前都收得到：

```python
unsubscribe = session.subscribe(lambda event: print(event.type))
try:
    await session.say("继续")
finally:
    unsubscribe()
```

读记录：`runtime.store` 是只读视图，写只经过 `session` 或 `registry`：

```python
entries = await runtime.store.path(session.id)  # 当前分支，按顺序
sessions = await runtime.store.list(cwd=os.getcwd())  # 这个工作区的全部会话
mine = await runtime.store.list(cwd=os.getcwd(), agent="example")  # 只要这个智能体的
for agent in runtime.agents.list():
    print(agent.id, agent.name, agent.description)
```

## 工作流工具

节点是普通函数，同步或 `async` 都行。它收到一个只读映射（调用方输入 + 已经跑完的节点输出）
和本次调用的 `ToolContext`（`session_id`、`cwd`），返回一个映射合并进本次 run，或返回
`None` 表示没有新输出。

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

把 `peptide_workflow` 写进智能体 YAML 的 `tools`，模型才会看到它。工具返回的 JSON 里，
`steps` 是每个节点收到的 `inputs` 和自己的 `outputs`，`outputs` 是合并后的结果。结果太长
时只保留尾部，完整 JSON 写进临时目录下的文件，文本里给出路径，用 `read` 就能读全。

边界：

- 只有顺序节点。没有条件边、并行、环形图，需要分支就在节点内部判断，或者拆成多次调用。
- 不保存中间状态，不能从中间节点开始。一次 run 要么跑完，要么停在失败的节点，下一次调用
  从第一个节点重来。
- 节点失败会停在那个节点，工具结果里带已完成节点的输入输出和失败前的整体状态（包成
  `WorkflowFailed`），太长时同样落到临时文件。
- 整次 run 受 `workflow_tool(..., timeout_s=...)` 约束，默认 600 秒。超时只让工具调用
  返回，已经开始的同步节点不会被强行停掉。
- 节点里的 `print()` / `logging` 只到进程输出，不进模型上下文。模型需要用来决策的东西，
  放进返回的 mapping。
- 工作流作为一个 Tool 不声明文件读写，节点内部碰过的文件不会进入压缩摘要的文件清单。需要
  保留就让节点把路径写进输出。

## 目录

```
app/
  core/           内核：消息、循环、工作流、工具、事件、时钟与 id
  llm/            litellm 客户端、消息转换、token 估算、错误分类
  store/          会话文件、条目、投影
  agent/          会话、注册表、智能体清单、压缩、分支摘要、技能、转录
  resources/      随版本发布的 agents/ 和 skills/
  settings.py     部署参数的默认值（表路径、默认模型）
  bootstrap.py    唯一的组装点
models.yaml       允许使用的模型和输入能力
providers.yaml    每个模型前缀的端点、是否需要 Key
tests/            测试
```

依赖只能单向，外层可以依赖内层，反过来不行：
`settings.py` → `core/` → (`llm/`, `store/`) → `agent/` → `bootstrap.py`。
`app/core` 不认识会话文件也不认识模型 SDK，`Agent` 拿一个 `StreamFn` 就能用假模型跑完一场
run；会话文件只有 `app/store/session_file.py` 碰，其它包走 `SessionStore` 协议。

## 开发

```bash
uv run pytest -q                # 全部测试
uv run ruff check               # 代码检查
uv run ruff format --check      # 格式检查（含 Markdown 里的 Python 代码块）
```

测试不需要数据库或网络；会话测试在 `tmp_path` 下建真文件。

## Docker

容器里的路径和本机一样（`~/.silico` 就是 `/root/.silico`），所以直接挂这两个目录，
不加任何环境变量：

```bash
docker build -t silico .
docker run --rm -it \
  -v "$HOME/.silico/provider-keys.json:/root/.silico/provider-keys.json:ro" \
  -v "$HOME/.silico/sessions:/root/.silico/sessions" \
  -v "$PWD/demo.py:/app/demo.py" \
  silico python demo.py
```

Key 文件只读挂载，容器不会改写它；会话目录不挂的话，容器一停会话就没了。
镜像里还打包了 `providers.yaml` 和 `models.yaml`，换部署配置就是重新构建镜像。
智能体和技能也打进镜像，启动不访问网络。

## 其它

- [`AGENTS.md`](AGENTS.md)：改这个仓库要遵守的规则。
- [`docs/research-agents.md`](docs/research-agents.md)：四个科研智能体的业务需求记录（尚未
  实现）。
- 仓库目前没有 `LICENSE` 文件，对外使用前补一份。
