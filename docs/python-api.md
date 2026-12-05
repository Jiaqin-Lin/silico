# Python API

README 里的 `demo.py` 之外，下面这些操作都用同一套 API。假设 `runtime` 已建好，`session`
来自 `runtime.registry.create(...)` 或 `runtime.registry.open(...)`。

## 接着聊

`registry.open(cwd, session_id)` 只在该工作区的目录里找，找不到抛 `UnknownSession`；打开时
按文件里记的 agent id 找回配置，不需要再传一次。

```python
import os

session = await runtime.registry.open(cwd=os.getcwd(), session_id="上次打印的 id")
await session.say("继续")
```

`registry.create(agent_id, cwd)` 只接受清单里存在的 id，先给 id 和 header，第一条消息写进
去时才建文件。会话目录默认是 `~/.silico/sessions/<编码后的工作目录>/`；脚本可以用
`build_runtime(sessions_dir=...)` 换别的路径（测试就是这么做的）。

## 切换模型与思考强度

从下一次请求生效，选择以 entry 写进会话文件，重开还在：

```python
await session.set_model("openai/gpt-4o-mini")
await session.set_thinking_level("high")
```

## 发图片

图片先做格式转换、尺寸压缩和大小限制，再内联写进会话文件：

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

## 分叉

把叶子指针移到某条说完的 assistant 回复上，不发请求，下一句话从新位置开始：

```python
entries = await runtime.store.path(session.id)
answers = [e for e in entries if e.type == "message" and e.message.role == "assistant"]

result = await session.switch_branch(
    from_entry_id=answers[-2].id,
    summarize=True,  # 把离开的分支摘要后带回来，默认不摘要
)
print(result.summary_entry_id, result.summary_error)

await session.say("换个角度再解释一次")
```

想切过去并立刻提问，用 `tree()`，它会在切换后跑一轮：

```python
result = await session.tree(
    from_entry_id=answers[-2].id,
    text="换个角度再解释一次",
    summarize=True,
)
print(result.run.output)
```

两条拒绝规则都在写入之前生效，会话原封不动：用户消息、带 `tool_calls` 的回答和工具结果都
不是分叉点（抛 `NotABranchPoint`）；目标就是当前分支末尾时没有“离开的分支”，
`summarize=True` 抛 `NothingToSummarize`。

## 手动压缩

不等上下文超限，直接摘要较早的轮次。主动压缩在每次请求前也会检查用量，超过阈值就自动做；
模型报上下文溢出或符合条件的输出截断时，压缩后重试一次。

```python
result = await session.compact()
print(result.tokens_before, "->", result.tokens_after)
```

## 插话与跟进

`steer()` 让运行中的一轮在下一步之后看到新消息；`follow_up()` 让本来要停下来的 Run 再走
一轮。队列只在当前进程内存里，没有 Run 时调用抛 `NotRunning`。

```python
follow_up_id = await session.follow_up("最后用中文总结一下")
state = await session.input_state(follow_up_id)
print(state.status, state.reason)
```

`status` 依次是 `queued`、`placed`、`done`、`unanswered`；`reason` 说明为什么结束（例如
`max_steps`）。

## 订阅运行事件

`unsubscribe()` 之前都收得到。事件不落盘，会话文件里只有 entry。

```python
unsubscribe = session.subscribe(lambda event: print(event.type))
try:
    await session.say("继续")
finally:
    unsubscribe()
```

## 读记录

`runtime.store` 是只读视图，写只经过 `session` 或 `registry`：

```python
entries = await runtime.store.path(session.id)  # 当前分支，按顺序
sessions = await runtime.store.list(cwd=os.getcwd())  # 这个工作区的全部会话
mine = await runtime.store.list(cwd=os.getcwd(), agent="example")  # 只要这个智能体的

for agent in runtime.agents.list():
    print(agent.id, agent.name, agent.description)
```

## 工作流工具

固定的多节点流程写成 `Workflow`，用 `workflow_tool()` 包成普通 Tool。节点是普通函数，同步
或 `async` 都行，按执行顺序收到一个只读映射（调用方输入 + 已经跑完的节点输出）和本次调用的
`ToolContext`（`session_id`、`cwd`），返回一个映射合并进本次 run，或返回 `None` 表示没有
新输出。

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

- 只有顺序节点。没有条件边、并行、环形图；需要分支就在节点内部判断，或者拆成多次调用。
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
