# plan.md — 把 agent 内核对齐 pi

> 存储部分已被 `docs/local-runtime.md` 取代：会话改用文件，租约表、reaper、`RunEvent`
> 审计整套删除。本文的 §2、§3、§5.1、§6.2 里和存储相关的条目、§6.3 的不变量 10–12
> 都作废；分层规则（§4）、钩子（§6.1）、内核行为（不变量 1–9）、分支摘要（13）和
> 资源累积（14）仍然有效。阶段 3 已删掉这些代码，下面的原文保留，只在相关行后面标注
> “已作废”。

目标：让 `reuben-agent` 的核心功能与细节和 pi 的 agent 层一致；结构、命名、职责边界都能和
`~/Documents/pi` 一一对照。完成后，任何"pi 里这个行为怎么做"的问题，都能在我们的仓库里指出
对应的文件和函数。

不涉及 graph、节点、YAML 工作流。那是下一步。

参考源码（对齐时按需打开）：

| pi 路径 | 内容 |
|---|---|
| `packages/agent/src/types.ts` | `AgentOptions`（7 个钩子）、`AgentEvent`、`AgentTool` |
| `packages/agent/src/agent-loop.ts` | `runAgentLoop`：一轮一轮的纯循环 |
| `packages/agent/src/agent.ts` | `Agent` 类：状态、订阅、abort、队列 |
| `packages/coding-agent/src/core/agent-session.ts` | `AgentSession`：队列、压缩触发、持久化的组合层 |
| `packages/coding-agent/src/core/session-manager.ts` | entry 树、投影、分支、compaction entry |
| `packages/coding-agent/src/core/compaction/` | 切点、摘要、分支摘要 |
| `packages/durable/src/truncate.ts` | 工具输出截断（行列双限） |

---

## 1. 对齐原则

1. **对齐边界和词汇，但也有我们不需要对齐的**：包怎么分、每个概念叫什么、谁依赖谁要对齐；没有 TUI、
   没有 extensions、不做并行工具调用，这些差异保留。存储已改成 JSONL，和 pi 对齐。
2. **一个概念一个文件，文件按概念命名**，不按大小拆。
3. **依赖只能单向**：内层不知道外层。具体规则见 §4。

判据：如果一段代码需要在两个包之间来回跳才能理解，就是没对齐。

## 2. 非目标

**决定不做**（不是延后，是定下来了）：

- 并行工具调用：没有必要性。`toolExecution` 只有 `"sequential"`，也不留参数
- `asides` 输入通道：只保留 `steer` / `follow_up` 两种
- extensions / MCP / codemode：pi 里确实都有，但都是**扩展层的可选能力**（`coding-agent/src/extensions/`
  下，CLI 当作内置扩展加载，codemode 还需要 `defaultTools: ["+codemode"]` 才激活），不对齐
- TUI / render 层：pi 的 render 是往终端画工具调用的，我们没有终端界面

**做**（已确认）：

- 分支摘要：**由调用方决定**（`tree(..., summarize=True)`），默认不摘要，见 §5.1
- 文件操作累积：压缩摘要时扫一遍被压掉的工具调用，攒出"读过 / 改过"附在摘要末尾。
  不照抄 pi 的硬编码工具名，而是让工具声明 `Tool.resources(args) -> (reads, writes)`
- 多实例互斥：会话租约表 + fencing epoch，**不留内存快速路径**（不变量 11、12）（已作废，见 docs/local-runtime.md）
- 崩溃恢复：reaper 扫"`running` 但租约过期"的 run，标 `failed` 并补事件（已作废，见 docs/local-runtime.md）
- 工具幂等：`unique (session_id, tool_call_id)`（已作废，见 docs/local-runtime.md）
- 四个内置工具：`read` / `write` / `edit` / `bash`（pi 的默认集）

## 3. 目标结构

```
app/
  core/                     # pi-agent-core：纯内核，不知道存储、不知道 agent
    messages.py             # 内容块、消息类型（沿用现有命名）
    events.py               # AgentEvent（流式，内存态）
    agent_loop.py           # run_agent_loop(...)：一轮一轮的纯函数
    agent.py                # Agent：订阅 + 把选项交给循环
    tools/                  # 与 pi 的 core/tools/ 同构
      registry.py           # Tool / ToolResult / ToolContext / define_tool / ToolRegistry
      read.py
      write.py
      edit.py
      bash.py
    tool_execution.py       # 工具调用执行、参数校验、结果修复
    truncate.py             # truncate_head / truncate_tail
    llm.py                  # StreamFn 协议 + DeltaHandler
    ids.py                  # IdSource
    clock.py                # Clock

  llm/                      # pi-ai：模型访问
    litellm.py              # StreamFn 的 litellm 实现
    convert.py              # 我们的 message <-> provider 消息
    estimate.py             # token 估算
    errors.py               # 错误分类（overflow / 限流 / 其他）
    config.py               # LLMConfig

  agent/                    # coding-agent/core：组合层
    session.py              # AgentSession：run 生命周期、持久化、队列接线
    queue.py                # InputQueue：steering / follow_up
    context.py              # transform_context 的默认实现
    audit.py                # AgentEvent -> RunEvent 的翻译
    config.py               # AgentConfig（YAML 加载）
    catalog.py              # 内置智能体清单：id -> 配置
    skills.py               # 现有 skills.py 平移
    compaction/
      prepare.py            # 找切点
      summarize.py          # 摘要请求 + 提示词
      entries.py            # CompactionSummary 相关的 entry 构造

  store/                    # 唯一的持久化层
    db.py
    session.py              # SessionReader / SessionStore 协议 + Entry/会话记录类型
    session_postgres.py
    lease.py                # 会话租约 + fencing epoch（多实例互斥）
    lease_postgres.py
    input.py                # 持久化的 steering / follow_up 队列
    input_postgres.py
    events.py               # EventStore 协议 + RunEvent/RunState 类型
    events_postgres.py
    projection.py           # entry 树 -> 消息（纯函数）
    migrations/

# 已作废（阶段 3）：上面 store/ 里的 db、session_postgres、lease*、input*、events*、
# migrations 全部删除；现在是 session.py + session_file.py + projection.py。
# 目标结构以 docs/local-runtime.md §7 为准。

  settings.py               # 原 config.py
  bootstrap.py              # 组装
```

文件数与现在相当（35 上下），变化是**切分方式**：`loop.py` 的六种职责被拆到六个文件。

## 4. 依赖规则

```
settings.py  ->  无
core/        ->  core/
llm/         ->  core/
store/       ->  core/
agent/       ->  core/  llm/  store/
bootstrap.py ->  全部
```

三条硬规则，写成测试：

1. `app/core` 里任何文件不得 import `app.agent`、`app.store`、`app.llm`
2. `app/store` 不得 import `app.agent`
3. `app/agent` 不得 import `app.llm.litellm`（只能依赖 `app.core.llm.StreamFn` 协议）

## 5. 命名对照
| 现在 | 对齐后 | 说明 |
|---|---|---|
| `app/agent/loop.py::AgentLoop` | `core/agent.py::Agent` + `core/agent_loop.py::run_agent_loop` | pi 的 `Agent` + `runAgentLoop` |
| `app/agent/conversation.py::Conversation` | `agent/session.py::AgentSession` | pi 的 `AgentSession` |
| `app/agent/interjections.py::Interjections` | `agent/queue.py::InputQueue` | `steer()` / `follow_up()` / `take_steering()` / `take_follow_up()` |
| `app/agent/profile.py::AgentProfile` | `agent/config.py::AgentConfig` + `agent/catalog.py::AgentCatalog` | `load_agent_config(path)` 读单个，清单按 id 查 |
| `loop.py::_context()` | `agent/context.py::transform_context()` | 变成可替换的钩子 |
| `loop.py::_ask()` | 走 `StreamFn` | 与 `llm/litellm.py` 解耦 |
| `loop.py::_run_tool_calls()` | `core/tool_execution.py::execute_tool_calls()` | |
| `loop.py::_execute()` | `core/tool_execution.py::execute_one()` | |
| `loop.py::_complete_tool_rounds()` | `core/tool_execution.py::complete_tool_rounds()` | |
| `loop.py::_InFlight` | `core/agent.py::PartialResponse` | 名字说清是什么 |
| `agent/compaction.py` | `agent/compaction/{prepare,summarize,entries}.py` | |
| `core/llm.py` | `core/llm.py`（协议）+ `llm/litellm.py`（实现） | 协议留内核层，与 pi 相同 |
| `app/infra/` | 拆成 `app/llm/` 与 `app/store/` | 去掉 infra 大杂烩 |
| `app/infra/events/types.py::Event` | `store/events.py::RunEvent` | 与 `core/events.py::AgentEvent` 区分 |
| `infra/tools/registry.py` | `core/tools/registry.py` | 与 pi 的 `core/tools/` 同构 |
| `infra/session/projection.py` | `store/projection.py` | 纯函数，仍属存储形状 |

保留原名：`Run`、`RunResult`、`RunStopReason`、`Entry`、`Skill`、`Usage`、`TextContent` /
`ToolCallContent`。这些是我们自己的产品概念，pi 没有对应物，改了反而更难对照。

### 5.1 会话命令对照

| pi 命令 | 语义 | 我们的对应 |
|---|---|---|
| `/tree` | 同一个 session 内移动 head，在新位置继续 | `AgentSession.fork(from_entry_id, text)`（已作废：现为 `tree(...)`） |
| `/fork` | 从早期消息开一个新 session | 不做 |
| `/clone` | 复制当前分支到新 session | 不做 |
| `/compact` | 手动压缩 | `AgentSession.compact(instructions)` |

离开一条分支时，pi 会在交互里问 `Summarize branch?`（No summary / Summarize / Summarize with
custom prompt）。我们把它做成调用方显式决定，**默认不摘要**：

```python
AgentSession.fork(
    from_entry_id: str,
    text: str,
    *,
    summarize: bool = False,          # 默认不调模型，0 成本
    summary_instructions: str | None = None,  # 对应 pi 的 "Summarize with custom prompt"
) -> ForkResult

ForkResult(run: RunResult, summary_entry_id: str | None, summary_error: str | None)
```

> 已作废（阶段 3）：`AgentSession.fork` 改名为 `AgentSession.tree`，`ForkResult` 改名为
> `TreeResult`，`CannotFork` 改名为 `NotABranchPoint`。参数和返回字段不变；
> `tree` 只改内存叶子，不再有 `move_to`。见 `docs/local-runtime.md` §4。

- `summarize=False`：不调模型，不产生任何额外 entry
- `summarize=True`：先算"旧 leaf → 共同祖先"的差集，再摘要
- 差集为空（目标就是当前 leaf）时不调模型，直接跑
- **摘要失败不阻塞导航**：照常切换并跑，`summary_error` 返回原因，`summary_entry_id` 为 `None`
  （与 pi 一致：`summaryText` 为空时走 `branch()` 而不是 `branchWithSummary()`）
- 摘要 entry 本身是一条普通 session entry，不新增事件类型；它写在下一条 run 开始之前，
  所以不产生该 run 的 `message_start` / `message_end`

## 6. 行为契约

### 6.1 `Agent` 的钩子（与 `AgentOptions` 一一对应）

```python
class AgentLoopConfig:  # app/core/agent_loop.py
    stream_fn: StreamFn
    get_request_options: Callable[[], Awaitable[StreamOptions]]
    tool_context: ToolContext
    convert_to_llm: Callable[[list[Message]], Awaitable[list[Message]]]
    transform_context: Callable[[list[Message]], Awaitable[list[Message]]] | None
    prepare_request: Callable[[], Awaitable[AgentContext | None]] | None
    prepare_next_turn: Callable[[TurnContext], Awaitable[TurnUpdate | None]] | None
    finish_turn: Callable[[TurnContext], Awaitable[TurnDecision | None]] | None
    get_steering_messages: Callable[[], Awaitable[list[Message]]] | None
    get_follow_up_messages: Callable[[], Awaitable[list[Message]]] | None
    before_tool_call: (
        Callable[[ToolCallContext], Awaitable[ToolCallDecision | None]] | None
    )
    after_tool_call: (
        Callable[[ToolResultContext], Awaitable[ToolResultOverride | None]] | None
    )


class AgentOptions(AgentLoopConfig):  # app/core/agent.py
    tools: list[Tool]  # 只用来建第一轮的 `AgentContext`，循环不读
```

工具不在 `AgentLoopConfig` 里：`run_agent_loop(prompts, tools, config, emit)` 用这组工具
建第一轮的 `AgentContext`，之后 context 在 `prepare_request` / `prepare_next_turn` /
`finish_turn` 里可以被整个换掉。`AgentOptions.tools` 也只是第一轮的初值。

循环的起点只有本次的 `prompts`：历史不通过 `run_agent_loop` 的参数传，而由
`prepare_request` 在第一次请求前给回来。

`get_request_options` 没有默认实现，`StreamOptions.model` 是必填字段：每次请求都必须点名
模型，内核不替调用方猜。裸跑 `Agent` 也要接这个钩子；默认模型在组合层（`LLMConfig.model`）。

调用点必须与 pi 一致：

| 钩子 | 何时调用 |
|---|---|
| `transform_context` | 每次请求前，`convert_to_llm` 之前 |
| `convert_to_llm` | 每次请求前，最后一步 |
| `get_request_options` | 每次 provider 请求前，`prepare_request` 之后 |
| `prepare_request` | 每次 provider 请求前（含第一次）；返回值即本次请求的完整视图 |
| `prepare_next_turn` | `turn_end` 之后、循环要继续时 |
| `finish_turn` | assistant 消息 + 全部工具结果发出后、`turn_end` 之前 |
| `get_steering_messages` | 当前轮工具执行完之后（`finish_turn` 没结束 run 时） |
| `get_follow_up_messages` | 没有工具调用、也没有 steering 时 |
| `before_tool_call` / `after_tool_call` | 每个工具调用的前后 |

`prepare_request` 的返回值是这次请求的**完整视图**，循环不会往里补任何东西。调用它时，
待发消息（本次 prompt、steering、follow-up、`prepare_next_turn` 追加的消息）已经 append 到
上下文，也已经被订阅者写进存储；但模型最终看到什么由它决定——压缩摘要、`context_edit`
隐藏掉的、半轮修复裁掉的，都要在返回值里体现。所以它不能只交回“历史的一部分”：
`AgentSession` 返回的是 `context_messages(project(...))`，刚交付的 steering / follow-up
消息正是经由文件回到这份视图里。返回 `None` 表示沿用当前上下文。

`Agent` 的公开方法：`prompt(message: Message)`、`subscribe(handler)`。它不保存对话：一轮 run 的 `messages`
放在 `AgentEnd` 事件里，后续请求的上下文由 `prepare_request` 交给它；取消 run 靠取消正在
`await` 的那个任务，`session.say()` 就是这么做的。

`prepare_next_turn` 目前**没有被 `AgentSession` 接上**。它压缩的活由 `prepare_request` 承担：
后者在每次请求前跑，看到的上下文是 `prepare_next_turn` 那份再加上之后 append 的消息（超集），
两边都调 `compact_threshold` 只是重复。钩子留在内核里，等它有一件 `prepare_request` 做不到的
事再接线——`TurnUpdate` 能往对话里**追加消息**（`prepare_request` 只能换上下文），
也能按这一轮的 `tool_results` 做剪辑（例如把过期的工具输出换成一句“需要重读”）。

### 6.2 事件分两层（已作废）

这是当前最需要改的结构问题：`EventType` 里同时有流式事件（`message_delta`，被 sink 跳过）和
审计事件（`run_finished`），导致内核绑死 Postgres。

> 已作废（阶段 3）：`RunEvent`、`EventBus`、`BatchedEventSink`、`EventStore` 全部删除。
> 现在只有 `core/events.py::AgentEvent`，只在进程内分发，不落盘。见
> `docs/local-runtime.md` §2、§7。

```
core/events.py   AgentEvent（内存，订阅者消费）
  agent_start / agent_end
  turn_start / turn_end
  message_start / message_update / message_end
  tool_execution_start / tool_execution_end

store/events.py  RunEvent（持久，审计）
  run_started / run_finished / run_failed / run_cancelled
  turn_start / turn_end            # 便于按轮查询
  message_start / message_end
  tool_started / tool_finished
  compaction_start / compaction_end
```

翻译只在 `agent/audit.py` 一处，且 `RunEvent` 的 payload 形状保持现状（不改表结构）。

### 6.3 必须锁住的不变量

这些行为现在大多已有，但没有测试锁。做扎实 = 全部有测试：

1. 工具结果顺序 == assistant 消息里 tool_calls 的顺序
2. `stop_reason == "length"` 且带 tool_calls：不执行，合成失败结果（每个 call 一条）
3. 工具参数非法：不执行，返回错误结果
4. `stop_reason == "length"` 且无 tool_calls 且 `output_tokens < max_tokens`：判定截断
5. 取消：正在等待任务被 `cancel()` 时，保留在途 assistant 片段，标记 `aborted`
6. 半轮工具（有 call 无 result）：`complete_tool_rounds` 丢弃，不发给模型
7. overflow / 截断：只做一次"压缩 + 重试"，第二次失败就结束
8. 循环终止条件：无 tool_calls → 取 follow_up → 仍无 → `agent_end`
9. 上下文只在 `transform_context` / `prepare_next_turn` / `prepare_request` 处变更
10. 一次 run 的完整事件序列：golden 快照测试（已作废：事件不落盘，见 docs/local-runtime.md）
11. 租约：同一 session 只能有一个有效 epoch；过期持有者的任何写入被拒（`LeaseLost`）（已作废，见 docs/local-runtime.md）
12. 跨进程插话：A 进程 `steer()`，B 进程跑的 run 能在下一个轮询点看到（已作废，见 docs/local-runtime.md）
13. tree 摘要：`summarize=False` 时零模型调用；`summarize=True` 且差集为空时抛
    `NothingToSummarize`，仍然零调用；摘要失败时导航正常完成
14. 资源累积：摘要里的 reads/writes 来自工具声明的 `resources()`，不来自工具名硬编码

## 7. 能力覆盖矩阵（"做完即对齐"的证明）

| 能力 | pi 参考 | 落点 | 验收 |
|---|---|---|---|
| turn 循环 | `agent-loop.ts` | `core/agent_loop.py` | 不变量 1、8 |
| 工具执行与修复 | `agent-loop.ts` | `core/tool_execution.py` | 不变量 1–4、6 |
| 工具输出截断 | `durable/src/truncate.ts` | `core/truncate.py` | 行列双限、不切半行 |
| 流式事件 | `types.ts::AgentEvent` | `core/events.py` | 不变量 10 |
| 状态与订阅 | `agent.ts::Agent` | `core/agent.py` | 不需要 Postgres 可跑 |
| 队列（steer/follow-up） | `agent-session.ts` | `agent/queue.py` | 不变量 8 |
| 上下文变换 | `transformContext` | `agent/context.py` | 不变量 9 |
| 压缩（切点/摘要） | `compaction/compaction.ts` | `agent/compaction/` | 阈值触发 + 只重试一次 |
| 分支摘要 | `compaction/branch-summarization.ts` | `agent/compaction/branch.py` | tree 后新分支能看到旧分支的摘要 |
| 会话树与投影 | `session-manager.ts` | `store/session.py`、`store/projection.py` | 现有测试保持绿 |
| 会话切换（`/tree`） | `session-manager.ts::branchWithSummary` | `AgentSession.tree()` | 不变量 13 |
| 内置工具 | `core/tools/` | `core/tools/{read,write,edit,bash}.py` | 与 pi 默认集一致 |
| 资源累积 | `compaction/utils.ts` | `core/tools/registry.py::resources`、`agent/compaction` | 不变量 14 |
| 多实例互斥 | （pi 无对应） | `store/lease.py`（已作废，见 docs/local-runtime.md） | 不变量 11、12（已作废） |
| Skill | `core/skills` | `agent/skills.py` | 现有测试保持绿 |
| 审计事件 | （pi 无对应） | `agent/audit.py`（已作废，见 docs/local-runtime.md） | 事件序列快照（已作废） |

## 8. 阶段

每个阶段结束都要：`pytest` 全绿、`ruff check` 干净、单独提交。不允许跨阶段混改。

### P0 规则与骨架（半天）

- [x] 写 `AGENTS.md`：一概念一文件、导出函数一行说明、不用布尔开关参数、状态用 tagged union
- [x] 建空目录与 `__init__.py`，只搬不移：先让 import 路径通
- [x] 加依赖规则测试：`tests/test_layers.py`，扫描 `app/` 的 import 并断言 §4
- [x] 验收：`pytest tests/test_layers.py` 绿

### P1 分层搬运（1–2 天，零行为变化）

- [x] `app/infra/llm/*` → `app/llm/*`，`LLM` 协议移到 `core/llm.py`，改名 `StreamFn`
- [x] `app/infra/{session,events}/*` → `app/store/*`，`Event` → `RunEvent`
- [x] `app/infra/tools/*` → `core/tools/`（`registry.py` + 四个工具文件）
- [x] `app/skills.py` → `app/agent/skills.py`
- [x] `app/config.py` → `app/settings.py`
- [x] 验收：现有 20 个测试文件全绿，无断言改动

### P2 事件分层（2 天）

- [x] 新增 `core/events.py::AgentEvent`（tagged union，pydantic）
- [x] `store/events.py::RunEvent` 保留现有 13 种类型，payload 不变（已作废，见 docs/local-runtime.md）
- [x] `agent/audit.py`：`AgentEvent → list[RunEvent]`，负责分配 entry id（已作废，见 docs/local-runtime.md）
- [x] `Agent` 不再 import 任何 store 模块；`EventBus` 从 `core` 移除（已作废，见 docs/local-runtime.md）
- [x] 验收：`Agent` 用一个假订阅者就能跑完一场 run（无数据库）；audit 有单测（已作废，见 docs/local-runtime.md）

### P3 内核化（3 天，本计划的核心）

- [x] `core/agent_loop.py::run_agent_loop`：纯循环，接收 `AgentLoopConfig`（7 个钩子的子集）
- [x] `core/agent.py::Agent`：订阅 + `prompt()`
- [x] `core/tool_execution.py`：`execute_tool_calls` / `execute_one` / `complete_tool_rounds`
- [x] `core/truncate.py`：`truncate_head` / `truncate_tail`（2000 行 / 50KB，不切半行）
- [x] `core/tools/`：补齐 `read` / `write` / `edit` / `bash`（pi 默认集），统一走截断与资源声明
- [x] `core/clock.py`、`core/ids.py`：可注入，`Agent` 与 `Entry` 构造都从参数拿
- [x] 删掉 `loop.py`（内容全部搬完）
- [x] 验收：6.3 的不变量 1–10 各有测试；`app/core` 依赖测试仍然绿

### P4 组合层（3 天）

- [x] `agent/session.py::AgentSession`：`say()`、`compact()`、`fork()`、`steer()`、`follow_up()`，
      内部只用 `Agent` + `store` + `queue`（`fork` 现名 `tree`）
- [x] `store/lease.py`：获取 / 续租 / 释放，`epoch` 写入每个 store 写操作（已作废，见 docs/local-runtime.md）
- [x] `store/input.py`：持久化的 `steer` / `follow_up` 队列，run 内轮询（已作废，见 docs/local-runtime.md）
- [x] 删掉内存里的 `_exclusive` 与 `_runs` 字典（不保留快速路径）（已作废，见 docs/local-runtime.md）
- [x] `agent/queue.py::InputQueue`（DB 之上的一层，不是内存真值）（已作废，见 docs/local-runtime.md）
- [x] `agent/context.py::transform_context`：system prompt + skills 注入 + 半轮修复
- [x] `agent/compaction/`：`prepare` / `summarize` / `entries` / `branch` 四文件
- [x] 阈值压缩接到 `prepare_request`（每个请求前，此时待发的 prompt 已在上下文里）；
      overflow 恢复接到 `finish_turn`；`prepare_next_turn` 保留但不接线（见 §6.1）
- [x] 删掉 `conversation.py`、`interjections.py`、`profile.py`、`compaction.py`
- [x] 验收：现有会话/压缩/技能/插话测试全绿；不变量 11、12 有测试（两个连接互相抢租约）（已作废，见 docs/local-runtime.md）

### P5 细节补齐（3–4 天）

- [x] 分支摘要：**由调用方决定**（`fork(..., summarize=True)`），默认不摘要（§5.1）。
      `BranchSummaryMessage` + 迁移 0009（`entry_kind_check` 加 `branchSummary`）+ `fork()` 在
      `move_to` 之后 append + `convert_to_llm` 渲染。提示词、preamble、资源清单格式**照抄 pi**
      （`compaction/branch-summarization.ts`、`compaction/utils.ts`），不改写
      （已作废：`fork` 改名 `tree`，`move_to` 和迁移都删除，见 docs/local-runtime.md §4、§7）
- [x] 资源累积：`Tool.resources(args) -> (reads, writes)`，压缩时聚合后写在摘要末尾的
      `<read-files>` / `<modified-files>`（pi 的格式），并随下一次摘要继续累积
- [x] reaper：启动时扫 `run.status='running'` 且租约过期 → 标 `failed`、补 `run_failed` 事件、
      把半轮工具调用补成失败结果（已作废：改为下一次 `say()` 补工具结果，见 docs/local-runtime.md §6）
- [x] 工具幂等：`unique (session_id, tool_call_id)`（已作废：约束随迁移删除）
- [x] 截断由工具自己做：`read` / `bash` 在 handler 里调 `truncate_head` / `truncate_tail`
      并说明保留了哪些行；工具结果之上没有统一截断层
- [x] `RunEvent` 增加 `queue_update`（队列可见）（已作废：`RunEvent` 整套删除）
- [x] 工具结果失败时的 `details` 与模型可见文本一致性测试
- [x] `README`/`AGENTS.md` 补"如何新增一个工具 / 一个钩子"的例子
- [x] 验收：全部 `pytest` + `ruff`；不变量 13、14 有测试；
      `grep -RE "\bAgentLoop\b|Conversation|Interjections|AgentProfile|app\.infra" app` 无结果
      （`app.infra` 只在 `tests/test_layers.py` 的守卫断言里出现）

## 9. 可选补齐

- 任务状态机（`waiting` / `sleeping` / `join`）—— 与 graph 一起做
- `/fork`（新 session）与 `/clone`：pi 有，我们没有；等真有"另开一份工作"的需求再加

## 10. 完成标准（Definition of Done）

1. 目录与 §3 一致；没有任何文件同时承担两种职责
2. §4 的三条依赖规则由测试强制
3. `Agent` 能在没有数据库、没有 `AgentSession` 的情况下被单测驱动（假 `stream_fn` + 假订阅者）
4. §6.3 仍然有效的不变量都有测试，且测试名能读懂（如 `test_length_with_tool_calls_synthesizes_failures`）
5. §7 的每一行都能在仓库里指出对应文件
6. 现有测试文件保持绿；新增测试不少于 20 个
7. `AGENTS.md` 存在且被遵守（新文件按它的规则写）
