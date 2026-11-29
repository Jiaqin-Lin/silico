# 这个项目是怎么工作的

这份文档假设你第一次打开这个仓库，也没写过 agent。所有名词第一次出现时都会解释；
每一步都写明对应的文件。读完你应该能回答三个问题：

1. 用户说一句话之后，程序按什么顺序做了什么？
2. 每个文件、每个类负责哪一小块？
3. 想改某个行为，应该打开哪个文件？

想先看代码，建议按这个顺序读：

```
app/core/messages.py       一条消息长什么样
app/core/events.py         运行中会发出哪些事件
app/core/agent_loop.py     真正的循环
app/core/agent.py          给循环套上有状态的外壳
app/core/tool_execution.py 工具怎么被调用、失败怎么处理
app/agent/session.py       会话层怎么把这些拼起来（最长，最后读）
app/store/session.py       条目树在数据库里的形状
app/agent/audit.py         内存事件怎么变成存档事件
```

---

## 1. 一句话版本

这个程序让模型可以使用工具。它把一次对话变成一场循环：

```
用户说话 → 模型回答（可能要求调用工具）→ 程序执行工具
        → 把工具结果交回模型 → 模型继续回答 → …… → 模型不再要求调用工具
```

在循环之外，它还做三件事：

- 把对话存进 PostgreSQL，并且存成一棵**树**，可以在旧位置重开一条分支。
- 把每次运行的每一步记成**事件**，事后能按顺序回看。
- 允许多个进程同时跑不同的会话，但同一个会话同一时间只允许一个进程写。

## 2. 四个基本词

| 中文 | 代码里的名字 | 意思 |
| --- | --- | --- |
| 会话 | `session` / `AgentSession` | 一段持续的对话，存在数据库里：有 id、当前所在位置，和一棵条目树。 |
| 条目 | `Entry` | 会话里的一个节点，就是一条消息加上“它的上一条是谁”。 |
| 运行 | `run` | 从收到一句话，到给出最终回答的全过程。一次会话可以有很多次运行。 |
| 事件 | `AgentEvent` / `RunEvent` | 运行过程中发生的每一步。`AgentEvent` 只在内存里；`RunEvent` 会写进数据库。 |

围绕它们还有六个词：

| 中文 | 代码里的名字 | 意思 |
| --- | --- | --- |
| 租约 | `Lease` | “我有权写这个会话”的凭证，有持有人和过期时间，存在数据库里。 |
| 代次 | `epoch` | 可以理解成“第几任持有者”。租约每换一个持有人就加一；写数据库时带上它，过期的持有人会被拒绝。 |
| 插话 | `steering` | 运行中追加的消息，模型在下一步之后会看到。 |
| 追话 | `follow_up` | 本来要停下来了，再追加一轮。 |
| 压缩 | `compaction` | 把旧对话摘要成一段，替换掉原文，省下上下文长度。 |
| 分支摘要 | `branch summary` | 切回旧位置时，把离开的那段对话摘要成一段带回来。 |

## 3. 一次 `say()` 从头到尾

下面以 `runtime.session.say(...)` 为例。所有文件名都可以在仓库里找到。

### 3.1 进入会话层

1. **`AgentSession.say`**（`app/agent/session.py`）
   - 先调 `_ensure_session`，再调 `store.ensure`：这个会话不存在就建一行。
   - 然后进入 `_leased`，向 `session_lease` 表申请租约。

2. **拿租约**（`app/store/lease_postgres.py`）
   - 锁住 `session` 里这一行，再看 `session_lease`。
   - 没人持有：插入一行，`epoch = 1`。
   - 有人持有但已过期：接管，`epoch` 加一。
   - 有人持有且没过期：抛 `LeaseBusy`，会话层翻译成 `SessionBusy`，这次调用直接失败。
   - 拿到租约后，后台起一个任务，每 `租约时长 / 3` 秒续一次。如果续租被拒绝
     （租约已经被别人接管），就取消正在跑的对话；其他错误记日志后重试。

3. **准备这一轮要用的东西**（`AgentSession._prepare`）
   - 加载技能（`app/agent/skills.py`），拼出最终的 system prompt。
   - 从 `AgentConfig` 里选出这次允许使用的工具；有可被模型调用的技能时，
     即使配置里没写，也会自动补上 `read`。
   - 确定模型名：代理配置里写了就用配置的，否则用客户端的默认模型。这个名字同时决定
     后面用哪个 provider 的密钥。

4. **读出当前对话**（`AgentSession._run`）
   - `store.path(session_id)`：从 `current_entry_id` 开始，沿 `parent_id` 一路往上，
     拿到这条分支的全部条目。
   - `project()`（`app/store/projection.py`）：如果中间有压缩摘要，用摘要替换掉被它覆盖的旧条目。
   - `context_messages()`（`app/agent/context.py`）：去掉 system 消息、被中断的回答，
     以及“有工具调用但结果没配齐”的半轮。

5. **开始记录**（`app/agent/audit.py::Auditor.start_run`）
   - 生成 `run_id`，发出 `run_started` 事件，带上模型参数、工具名单、system prompt、
     开始前的位置。

### 3.2 组装内核

6. **定义回调**（`AgentSession._run` 内部的几个函数）
   - `transform_context`：每次请求前重建 system prompt、修掉半轮。
   - `convert_to_llm`：把分支摘要这类自定义消息翻译成模型能读的用户消息。
   - `prepare_request`：每次请求前检查阈值，超了就压缩再发。
   - `prepare_next_turn`：内核支持，但会话层**故意不接**（原因见 `docs/plan.md`
     §6.1 末尾），留着等问题。
   - `finish_turn`：判断工具轮数是否用完、是否要压缩重试、是否记下错误。
   - `take_steering` / `take_follow_up`：从数据库队列里取一条消息。
   - 这些回调就是“内核遇到不知道的事，回头问会话层”的接口。

7. **组装 `Agent`**（`app/core/agent.py`）
   - `AgentOptions` 收下模型函数、初始消息、工具、所有回调。
   - `Agent` 订阅两个监听器：`auditor.handle`（记事件）和 `record`（累计用量和最后一条回答）。

8. **`agent.prompt(text)`** 进入 `app/core/agent_loop.py::run_agent_loop`。

### 3.3 循环本身

一轮（turn）指“请求一次模型，并处理它要求的工具”。

```
发出 agent_start
把这句话本身作为一条 user 消息记进上下文

循环：
  如果上一轮刚结束：
      prepare_next_turn   ← 内核会问；会话层现在不接，所以什么也不做
      取一条 steering     ← 有就这一轮一起发
  发出 turn_start
  把准备好的消息、steering 消息写进上下文
  prepare_request         ← 可能压缩上下文、换参数
  transform_context       ← 重建 system prompt，去半轮
  convert_to_llm          ← 自定义消息翻译成模型可读
  请求模型（流式，边生成边发 message_update）
  得到一条 assistant 消息，看 stop_reason：
      error / aborted → 调 finish_turn，发出 turn_end，结束
                    （error 可以按钩子的要求再试一次；aborted 直接结束）
      带工具调用      → 执行工具，每个调用产生一条 toolResult 消息
      只是文本        → 没有工具要跑
  调 finish_turn          ← 步数到了？要压缩重试？记错误？
  发出 turn_end
  取一条 steering；有工具调用或有 steering → 继续下一轮
  否则取 follow_up；有 → 继续
  否则结束，发出 agent_end
```

9. **请求模型**（`AgentSession` 里的 `stream_fn`，实际是 `app/llm/litellm.py::LLMClient`）
   - 收到 `StreamRequest`（消息、工具说明、参数）。
   - 先按模型名的前缀查 `providers.yaml`（`LLMConfig.provider_for`），拿到这个 provider
     自己的 `api_key` 和 `base_url`；前缀不在表里、或者声明的变量是空的，直接抛
     `ConfigError`，请求不会发出去。
   - 逐块读流，每个文本或思考片段回调一次，变成 `message_update` 事件。
   - 返回一条 `AssistantMessage`，`stop_reason` 是下面五种之一：
     `stop`（正常说完）、`length`（撞到输出上限）、`tool_use`（要调工具）、
     `error`（模型侧失败）、`aborted`（被取消）。

10. **执行工具**（`app/core/tool_execution.py`）
    - 模型给的工具调用按它写下的顺序逐个执行，不并行。
    - 每个调用：参数校验 → `before_tool_call` 钩子 → 跑工具（有超时）→
      `after_tool_call` 钩子 → 生成一条 `toolResult` 消息。
    - 失败不会中断运行：参数不合法、工具不存在、超时、抛异常，都变成
      `is_error=True` 的结果，交回给模型。
    - 如果模型的回答因为撞到输出上限而被截断（`stop_reason == "length"`），
      它给的工具调用一律不执行，全部合成“参数可能不完整”的失败结果。

11. **`finish_turn` 决定要不要继续**
    - 工具轮数到了 `max_steps`：结束，并把最终结果记成 `max_steps`。只数工具轮，
      因为只有它会让循环继续下去；模型正常给完答案的那一轮不算，也不会被它砍掉——
      那一轮后面本来就该去取 `follow_up`。
    - 模型报的是“上下文太长”，或者回答被截断但输出还没到上限：压缩一次，
      丢掉失败的回答，重试一次。只重试一次。
    - 其他错误：记下来，等这一轮结束后收尾。

12. **队列**
    - `steering` 优先：每次只取一条，所以一连串插话不会挤掉模型本来要做的那一轮。
    - 没有工具调用、也没有 steering 时，才看 `follow_up`。
    - 两者都没有，循环结束。

### 3.4 与此同时：记账

13. **`Auditor` 在旁听**（`app/agent/audit.py`）
    - 收到 `AgentEvent` 后翻译成 `RunEvent`，通过 `EventBus` 发出去。
    - 它是全项目唯一给条目分配 id 的地方。
    - assistant 消息先压住，等这一轮结束再写进 `entry` 表。原因：压缩重试时要能丢掉
      这条失败的回答，不能先写进去。
    - 工具结果一产生就写，但写之前先把压住的 assistant 消息落库，保证条目链的顺序是
      “assistant 在前、toolResult 在后”。

14. **事件怎么入库**（`app/store/bus.py`、`app/store/sink.py`）
    - `EventBus` 只在本进程内分发，不碰数据库。
    - `BatchedEventSink` 订阅所有事件，先攒在内存，攒够一批或收到结束类事件就写库。
    - 写库由 `PostgresEventStore` 完成：插 `run_event`，同时更新 `run` 表的状态。

### 3.5 收尾

15. **四种结局**
    - 正常：`finish_run("completed")`。
    - 工具轮用完：`finish_run("max_steps")`。
    - 出错：`fail_run(...)`，带错误信息。
    - 被取消：`cancel_run(...)`，然后继续抛 `CancelledError`，不返回结果。

16. **收尾**
    - 把这场运行的排队消息收掉：被取走的标成 `done`（正常结束）或 `unanswered`
      （带上停止原因）；没被取走的标成 `unanswered` / `run_ended`。不删行，
      发消息的人随时能查到自己那条最后怎么了。
    - 上一代遗留、还能读到的消息不可能再送达，新的运行一拿到租约就标成
      `unanswered` / `aborted`。
    - 停掉续租任务，释放租约。
    - 返回 `RunResult`：输出文本、步数、用量、停止原因、本次产生的消息。
      如果你想读整条分支，用 `runtime.store.path(session_id)`。

## 4. 四层结构

```
settings.py                     最底层：只读环境变量

core/                           内核：消息、循环、工具、事件
                                不知道数据库，不知道 litellm，不知道会话

llm/            store/          模型访问 / 存储
（调模型）      （存东西）

agent/                          组合层：会话、租约、压缩、队列、审计、技能

bootstrap.py                    唯一组装点：把上面全部接起来
```

箭头表示“谁可以依赖谁”：上面依赖下面，下面不能反过来。

三条规则由测试强制（`tests/test_layers.py`，扫描源码里的 import）：

1. `app/core` 不能 import `app.agent`、`app.store`、`app.llm`。
2. `app/store` 不能 import `app.agent`。
3. `app/agent` 不能 import `app.llm.litellm`，只能依赖 `app/core/llm.py` 里的 `StreamFn` 协议。

为什么这样分：

- **内核能单独测试。** 给 `Agent` 一个假的模型函数和假的订阅者，就能跑完一场对话，
  不需要数据库。`tests/test_agent.py` 就是这么做的。
- **换模型客户端不影响会话逻辑。** 会话层只认 `StreamFn` 这个协议：给请求、回调片段、
  返回一条消息。具体用哪家服务是 `app/llm` 的事。
- **换存储不影响内核。** 事件、消息的形状在内核里定义；怎么落库是 `app/store` 的事。

## 5. 每个文件做什么

### 5.1 `app/core`：内核

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `messages.py` | `Message`、`UserMessage`、`AssistantMessage`、`ToolResultMessage`、`CompactionSummaryMessage`、`BranchSummaryMessage`、`Usage`、各种内容块 | 一条消息的完整形状。全部不可变。 |
| `events.py` | `AgentEvent` 的九种事件 | 运行中的流式事件：开始、结束、每轮、每条消息、每次工具执行。 |
| `agent_loop.py` | `run_agent_loop`、`AgentLoopConfig`、`AgentContext`、`TurnContext`、`TurnDecision`、`TurnUpdate`、`RequestOverrides` | 真正的一轮一轮的循环。无状态，所有外部问题都通过回调问出去。 |
| `agent.py` | `Agent`、`AgentOptions`、`AgentState` | 给循环套一个外壳：保存消息和工具、分发事件、提供 `prompt` / `abort` / `wait_for_idle`。 |
| `tool_execution.py` | `execute_tool_calls`、`execute_one`、`fail_tool_calls_from_truncated_message`、`complete_tool_rounds` | 调用工具：校验参数、执行钩子、处理超时和异常、保证“每个调用一条结果”。 |
| `truncate.py` | `truncate_head`、`truncate_tail`、`Truncation` | 按行数和字节数截断长文本，不切半行。 |
| `llm.py` | `StreamFn` 协议、`StreamRequest`、`StreamOptions` | 内核眼里的“模型”：给请求和回调，返回一条消息。 |
| `ids.py` | `IdSource`、`Uuid7Ids`、`new_id` | 生成可按时间排序的 id。测试里可以换成递增 id。 |
| `clock.py` | `Clock`、`SystemClock` | 现在几点、过了多久。测试里可以手动拨表。 |
| `tools/registry.py` | `Tool`、`ToolRegistry`、`ToolContext`、`ToolResult`、`ToolFailure`、`@tool` | 工具的定义方式和注册表。`Tool.resources` 声明它读过/改过哪些文件。 |
| `tools/read.py` | `read` 工具 | 读文本文件，支持 `offset` / `limit`，超长时说明保留了哪些行。 |
| `tools/write.py` | `write` 工具 | 写文件，自动建父目录。 |
| `tools/edit.py` | `edit` 工具 | 按原文精确替换，要求每段原文唯一且不重叠。 |
| `tools/bash.py` | `bash` 工具 | 跑 shell 命令，合并标准输出和错误输出，保留末尾。 |
| `tools/path.py` | `resolve_path` | 把模型写的路径（可能带 `@`、`~`）变成文件系统里的绝对路径。 |

### 5.2 `app/llm`：模型访问

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `litellm.py` | `LLMClient` | `StreamFn` 的实现。调 litellm，支持流式，把异常包成 `stop_reason="error"` 的消息。 |
| `convert.py` | `to_openai_messages`、`from_litellm_response`、`from_litellm_chunks` | 我们的消息和 litellm/OpenAI 形状之间的互转，包括把流式片段拼成一条完整消息。 |
| `estimate.py` | `estimate_message_tokens`、`context_tokens` | 估算 token 数。中文按一字一 token，其他字符按 3.5 字符一 token。 |
| `errors.py` | `model_error`、`is_context_overflow` | 从异常里提取状态码和响应体；判断错误是不是“上下文太长”。 |
| `config.py` | `LLMConfig`、`ProviderConfig`、`load_providers`、`provider_name` | 请求默认值（温度、超时、重试），以及“模型前缀 → 密钥和地址”的表，加查表和报错。 |

### 5.3 `app/store`：存储

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `db.py` | `Database` | 连接池、事务、执行迁移。迁移按文件名排序，校验和写进 `schema_migrations`。 |
| `session.py` | `SessionStore` 协议、`Entry`、`SessionRecord`、`CURRENT` | 条目树的形状和读写接口。 |
| `session_postgres.py` | `PostgresSessionStore` | 具体 SQL：递归查分支、追加条目并串成链、移动当前位置、工具结果去重。 |
| `projection.py` | `project_entries`、`project` | 纯函数：把条目列表折叠成模型实际看到的条目。压缩在这里生效。 |
| `lease.py` | `LeaseStore` 协议、`Lease`、`LeasedSessionStore`、`LeaseBusy`、`LeaseLost` | 租约的形状，以及“带上租约写”的包装器。 |
| `lease_postgres.py` | `PostgresLeaseStore`、`require_lease` | 租约表的具体 SQL。写入前用共享锁确认租约仍有效。 |
| `input.py` | `InputStore` 协议、`QueuedInput` | 插话队列的形状。 |
| `input_postgres.py` | `PostgresInputStore` | 入队（必须有有效租约）、按代次取一条、按代次清理。 |
| `events.py` | `RunEvent`、`RunState`、`EventStore` 协议、14 种事件的 payload 模型 | 存档事件的形状和校验。 |
| `events_postgres.py` | `PostgresEventStore` | 批量写事件，同时维护 `run` 表的状态。 |
| `bus.py` | `EventBus`、`RunEvents` | 进程内的事件分发。`RunEvents` 负责给一次运行的 `seq` 递增。 |
| `sink.py` | `BatchedEventSink` | 缓冲事件、定时或攒够批量写库、失败重试、缓冲满时丢最旧的。 |
| `migrations/*.sql` | 0001–0011 | 建表和约束。改表只能加新文件。 |

### 5.4 `app/agent`：组合层

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `session.py` | `AgentSession`、`RunResult`、`ForkResult`、`SessionBusy` 等 | 对外的主入口：`say`、`fork`、`compact`、`steer`、`follow_up`。负责租约、初始上下文、各个钩子、收尾。 |
| `queue.py` | `InputQueue` | 队列的一层薄包装：每次只取一条，按代次隔离，收尾时标下每一条的下场。 |
| `context.py` | `transform_context`、`convert_to_llm`、`compose_system_prompt`、`context_messages` | 决定模型看到什么：system prompt、技能目录、去掉半轮和中断的回答。 |
| `audit.py` | `Auditor` | 把 `AgentEvent` 翻译成 `RunEvent`，分配条目 id，控制 assistant 消息什么时候落库。 |
| `config.py` | `AgentConfig`、`load_agent_config` | 读 YAML。未知字段直接报错。 |
| `skills.py` | `Skill`、`load_skills`、`find_skill`、`format_skill_block` | 扫描目录里的 Markdown，解析开头的 frontmatter，生成提示词里的技能清单。 |
| `compaction/prepare.py` | `prepare`、`Preparation` | 找切点：从哪条用户消息开始摘要，哪些最近的消息整段保留。 |
| `compaction/summarize.py` | `summarize`、`complete_summary`、`needs_recovery` | 发摘要请求、校验回复、判断一次失败要不要压缩重试。 |
| `compaction/entries.py` | `compaction_entry`、`CompactionResult` | 构造替换旧对话的那条摘要消息。 |
| `compaction/branch.py` | `collect_branch_entries`、`summarize_branch` | 算出 fork 离开了哪些条目，可选地给它们写摘要。 |
| `compaction/serialize.py` | `serialize_conversation` | 把消息串成纯文本，放进摘要请求。 |
| `compaction/resources.py` | `collect_resources`、`format_file_operations` | 问每个工具“这次调用读过/改过什么”，汇总成摘要末尾的文件清单。 |
| `compaction/errors.py` | `CompactionError`、`NothingToCompact`、`NothingToSummarize` | 压缩失败、没有可压缩内容、fork 时没有可摘要的分支。 |
| `reaper.py` | `reap_dead_runs`、`ReapedRun` | 启动时把死掉的运行判失败，补齐缺失的工具结果，收掉它的排队消息。 |

### 5.5 其它

| 文件 | 职责 |
| --- | --- |
| `app/settings.py` | `Settings`：从 `.env` 和环境变量读配置，缺必填项时报错。 |
| `app/bootstrap.py` | `build_runtime`：打开数据库、组装四个 store、事件总线、写入器、`AgentSession`，最后清理死运行。 |
| `providers.yaml` | provider 表：每个模型前缀对应哪个环境变量里的密钥、走哪个地址。 |
| `agents/example.yaml` | 一个代理配置的样例。 |

## 6. 类和它们的关系

```
调用方
  │  say / fork / compact / steer / follow_up
  ▼
┌──────────────────────────────────────────────┐
│ AgentSession                                 │
│  - 拿租约、算初始上下文、定义回调、收尾       │
└───┬───────────────┬───────────────┬──────────┘
    │               │               │
    ▼               ▼               ▼
SessionStore     LeaseStore      InputStore
（条目树）        （租约）         （插话队列）
    │               │               │
    └───────────────┴───────────────┘
                    ▼
               PostgreSQL

AgentSession 还创建一个 Auditor 和一个 Agent：

  Agent ──AgentEvent──▶ Auditor ──RunEvent──▶ EventBus
                                                 │
                                                 ▼
                                          BatchedEventSink
                                                 │
                                                 ▼
                                            EventStore

  Agent ──run_agent_loop──▶ StreamFn（模型）
                        └──▶ execute_tool_calls ──▶ Tool（read/write/edit/bash）
```

几条容易记的关系：

- `AgentSession` 是唯一同时认识租约、存储、队列、模型、工具和审计的地方。
- `Agent` 只认识内核里的东西：消息、工具、`StreamFn`、回调。它不认识任何 store。
- `Auditor` 是唯一把 `AgentEvent` 变成 `RunEvent` 的地方，也是唯一分配条目 id 的地方。
- `LeasedSessionStore` 是 `SessionStore` 的包装器：读操作原样转发，写操作自动带上租约。
- `PostgresEventStore` 写 `run_event` 时顺手更新 `run` 表，所以 `run` 表不是单独维护的。

## 7. 几个关键机制

### 7.1 会话是一棵树

每条 `Entry` 有 `parent_id`，会话有一个 `current_entry_id` 指向当前位置。
从当前位置沿 `parent_id` 往上走，就是“当前分支”。

```
user: 问题 A
  └─ assistant: 回答 A1
       ├─ user: 追问 B
       │    └─ assistant: 回答 B1      ← current_entry_id 在这里时，
       └─ user: 追问 C                    path() 返回 A → A1 → B → B1
            └─ assistant: 回答 C1
```

`fork` 做三件事：把 `current_entry_id` 移到旧条目、可选地在新位置上方写一条分支摘要、
从新位置继续跑。旧分支不会被删除，只是不再位于当前位置的上游。

### 7.2 投影：压缩之后模型看到什么

压缩会写一条 `CompactionSummaryMessage`，里面记着 `first_kept_entry_id`
（从哪条开始保留原文）。数据库里的旧条目一条都没删。

`project_entries` 的做法：找到最新的那条压缩摘要，把“摘要 + 从 `first_kept_entry_id`
到摘要之前的条目 + 摘要之后的条目”按顺序拼起来。模型只看到这个结果，看不到被摘要掉的原文。

这样设计的好处：原文还在，可以事后查；压缩只影响“发给模型的内容”。

### 7.3 两种事件

| | `AgentEvent`（`core/events.py`） | `RunEvent`（`store/events.py`） |
| --- | --- | --- |
| 存在哪 | 只在内存 | 写进 `run_event` 表 |
| 谁产生 | 循环 | `Auditor` 翻译出来 |
| 有没有条目 id | 没有 | 有 |
| 有哪些 | 开始/结束、每轮、每条消息、工具开始/结束 | 多了流式片段、压缩、队列、运行结局 |
| 用途 | 界面实时显示 | 事后审计、崩溃恢复 |

分成两种，是为了让内核不用认识数据库。内核只发 `AgentEvent`；
要不要存、怎么存，是 `agent/audit.py` 和 `store/` 的事。

### 7.4 租约和代次

问题：两个进程同时跑同一个会话，会互相覆盖对话记录。

做法：

- `session_lease` 表每个会话最多一行，记着持有人、代次、过期时间。
- 想写这个会话，先申请租约。被有效租约挡着就拿不到。
- 拿到租约后，每次写数据库都带上代次。写入的事务里会先锁住租约行，
  确认“这个代次现在还有效”，否则抛 `LeaseLost`，这次写入不生效。
- 租约每换一个持有人，代次加一。所以一个以为自己还活着、其实租约已经过期的旧进程，
  它的写入会被数据库拒绝，不会覆盖新持有人的内容。
- 过期时间由数据库的时钟判断，不是各进程自己的时钟。

代码：`app/store/lease.py`、`app/store/lease_postgres.py`、
`AgentSession._leased` 和 `AgentSession._keep`。

### 7.5 插话队列

两种消息：

- `steering`：模型正在干活，你希望它下一步之后就看到这句话。
- `follow_up`：模型本来要停了，你希望它再多做一轮。

它们都写进 `input_queue` 表，不在内存里。因此：

- A 进程可以给 B 进程正在跑的会话插话。
- 每条消息带着写入时的代次，只会交给持有那个代次的运行。
- 每次轮询只取一条：连续几条插话会分散到连续的几轮里，而不是一次全塞进去，
  让模型跳过本来要做的那一轮。

每行还记着自己的下场，所以发消息的人不用猜：

| `status` | 含义 |
| --- | --- |
| `queued` | 还在等，没人取 |
| `placed` | 已经放进某一轮，模型看过或即将看到 |
| `done` | 那场运行正常结束 |
| `unanswered` | 没有拿到回答，`reason` 说明为什么 |

`reason` 有四种：`max_steps`（工具轮用完了）、`error`（模型或运行失败）、
`aborted`（被取消，或者上一个进程死了）、`run_ended`（取到之前运行就结束了）。
行不会被删掉，所以任何时刻都能按 id 查到。

`steer()` / `follow_up()` 返回这个 id，`AgentSession.input_state()` 拿它查。

代码：`app/store/input_postgres.py`、`app/agent/queue.py`、
`AgentSession` 里的 `take_steering` / `take_follow_up` / `input_state`。

### 7.6 压缩

什么时候触发：

- 自动：每次请求前检查估算的 token 数。超过
  `context_window - reserve_tokens` 就压缩。
- 失败恢复：模型报“上下文太长”，或者回答被截断但输出还没到 `max_tokens` 上限。
  这时压缩一次并重试，只重试一次。
- 手动：调 `AgentSession.compact()`。

怎么切：

- 从最新往回数，保留大约 `keep_recent_tokens` 个 token 的原文。
- 切点一定落在一条用户消息上，避免模型看到“半轮”（只有回答没有提问）。
- 切点之前的内容交给模型写摘要；摘要格式是固定的几个小节（目标、进展、决定、下一步等）。

摘要里的文件清单：

- 压缩时扫一遍被摘要掉的工具调用。
- 对每个调用，问对应工具的 `resources(args)`：它读过什么、改过什么。
- 汇总后写在摘要末尾的 `<read-files>` / `<modified-files>` 里。
- 下一次压缩会带上上一次的清单，继续累积。
- 这里不按工具名判断，所以新增工具只要声明 `resources` 就会自动被算进去。

代码：`app/agent/compaction/` 下的 `prepare.py`、`summarize.py`、`entries.py`，
加上 `AgentSession._compact` 和 `compact_threshold`。

### 7.7 分支摘要

`fork(..., summarize=True)` 时：

1. 算出“当前分支有、目标分支没有”的条目（`collect_branch_entries`）。
2. 从新到旧保留到 token 预算用完为止；工具结果不收，因为工具调用本身已经说明了做了什么。
3. 发一次摘要请求。格式和压缩摘要接近（目标、约束、进展、决定、下一步），
   但提示词不同，摘要前面还会加一段“用户之前探索过另一条分支”的说明。
4. 把摘要写成一条 `BranchSummaryMessage`，放在新位置的上面。
5. 下一次请求时，`convert_to_llm` 把它渲染成一段用户消息。

默认不摘要（`summarize=False`），因为摘要要花钱调模型。摘要失败也不影响切换：
`ForkResult.summary_error` 会带回原因，对话照常继续。

只能在**说完话的 assistant 消息**上 fork；用户消息、带 `tool_calls` 的回答、工具结果都会抛
`CannotFork`，而且在动游标之前就拒绝，拒绝后会话原封不动。

如果目标就是当前分支的末尾，那么“离开的分支”是空的，此时 `summarize=True` 会抛
`NothingToSummarize`（和手动压缩空了抛 `NothingToCompact` 对称），游标不挪、不花模型调用；
这种情形本来也只需要 `say()`。

### 7.8 崩溃恢复

进程可能在对话跑到一半时死掉。数据库里会留下：一个状态还是 `running` 的运行，
以及可能没有配齐结果的工具调用。

`build_runtime` 启动时调用 `reap_dead_runs`：

1. 列出所有 `running` 的运行。
2. 如果它的会话还有有效租约，说明有人正在跑，跳过。
3. 否则申请租约（这会顺带把代次加一，让可能还活着的旧进程无法再写）。
4. 把这个会话上一代没送达的排队消息标成 `unanswered` / `aborted`，因为那场运行
   不会再来送它们了。
5. 找出最后一次“要求调用工具”的回答，把缺失的结果补成失败结果。
6. 写一条 `run_failed` 事件，让这次运行变成终态。

如果会话已经被删除，或者当前位置已经移走，就只写失败事件，不补条目——
硬补会把旧问题的回答接到别人的分支上。

### 7.9 工具

一个工具由四部分组成：

- 参数模型（`BaseModel`）：既用来校验，也用来生成给模型看的参数说明。
- 处理函数：同步或异步都行。同步的会放到线程里跑，不阻塞事件循环。
- 超时时间。
- `resources(args)`：这次调用读过和改过哪些文件。压缩摘要用它，不靠工具名猜。

失败怎么表示：

- 抛 `ToolFailure(content, details=...)`：模型看到 `content`，`details` 存进结果里给程序看。
- 抛 `ValueError`：被当成“拒绝了输入”，同样变成失败结果。
- 抛其他异常：被捕获，变成“工具失败：异常类型：消息”，运行继续。

输出太长怎么办：工具自己在处理函数里截断，并在文本里说明保留了哪些行。
`read` 保留开头，`bash` 保留结尾。外面没有第二道统一截断，因为只有工具自己知道
哪一部分更有用。

### 7.10 技能

技能是带 frontmatter 的 Markdown 文件（`SKILL.md` 或普通 `.md`）。加载后：

- 技能的名字和描述进入 system prompt 的技能清单，模型知道有哪些技能可用。
- 模型可以用 `read` 工具自己打开技能文件。
- 调用方也可以在 `say(..., skill="名字")` 里指定，把技能正文直接拼进这条消息。

`disable-model-invocation: true` 的技能不会出现在清单里，只能由调用方指定。

### 7.11 上下文组装

模型看到的消息不是数据库里原样的一份。从数据库到模型手里经过三步：

1. 运行开始时，`context_messages`：去掉 system 消息、被中断的回答，
   调用 `complete_tool_rounds` 丢掉“有调用没结果”的半轮。
2. 每次请求前，`transform_context`：重新放一条 system 消息在最前面（内容来自配置和
   技能清单，不是从数据库读的），再修一次半轮。
3. 每次请求前，`convert_to_llm`：把 `BranchSummaryMessage` 渲染成用户消息，
   其他消息原样通过。

为什么 system prompt 不存库：它每次都从配置重建，改了配置立刻生效，不会和旧记录打架。

### 7.12 错误分三层

| 层 | 例子 | 怎么处理 |
| --- | --- | --- |
| 工具 | 文件不存在、命令返回非零、超时 | 变成 `is_error=True` 的工具结果，模型看到后自己决定怎么办 |
| 模型 | 服务返回错误、输出被截断、被取消 | 记在 `stop_reason` 里，不抛异常；会话层决定重试还是收尾 |
| 基础设施 | 数据库连不上、租约丢了 | 往上抛；会话层写 `run_failed` 或 `run_cancelled`，再抛给调用方 |

## 8. 数据库里有什么

| 表 | 一行是什么 | 关键字段 |
| --- | --- | --- |
| `session` | 一个会话 | `id`、`agent`、`model`、`current_entry_id`（当前位置） |
| `entry` | 会话里的一个条目 | `id`、`session_id`、`parent_id`、`kind`、`payload`（消息 JSON）、`ord`（会话内递增序号） |
| `run` | 一次运行的状态 | `id`、`session_id`、`status`、`last_seq`、`stop_reason`、`error_message` |
| `run_event` | 运行中的一步 | `id`、`run_id`、`seq`（运行内递增）、`type`、`payload`、`ord`（会话内递增） |
| `session_lease` | 谁有权写这个会话 | `session_id`、`holder`、`epoch`、`expires_at` |
| `input_queue` | 一条排队的插话 | `id`、`session_id`、`kind`、`epoch`、`content`、`taken_at`、`status`、`reason`、`settled_at` |
| `schema_migrations` | 已执行的迁移 | `version`、`checksum`、`applied_at` |

几条约束值得知道：

- `entry` 的主键是全局唯一的 id，同时有 `(session_id, id)` 的唯一约束，
  父指针指向同一会话里的条目。
- 同一个会话里，同一次工具调用只能有一条结果（`0010_tool_result_identity.sql`），
  所以重试写入不会产生两条结果。
- `run_event` 的 `(run_id, seq)` 唯一，重复写入会被跳过。
- `session_lease` 的 `epoch` 必须大于 0；释放租约只是把 `expires_at` 设成现在，
  不删行，这样代次会一直往上加。

## 9. 一次运行的事件顺序

假设模型调用了一次工具，然后给出最终回答。写进数据库的事件大致是：

```
1  run_started       带输入、模型参数、工具名单、开始位置
2  message_start     用户消息（此时还没进入第 1 轮，step 为 0）
3  message_end       用户消息
4  turn_start        第 1 轮（step 变成 1）
5  message_start     assistant（占一个条目 id）
6  message_delta...  流式片段（默认不写库）
7  message_end       assistant 的完整内容
8  tool_started      某个工具调用开始
9  tool_finished     工具结束，带结果、是否失败、耗时
10 turn_end          第 1 轮结束
11 turn_start        第 2 轮
12 message_start     assistant
13 message_delta...
14 message_end       assistant 的最终回答
15 turn_end          第 2 轮结束
16 run_finished      带输出、步数、用量、耗时
```

对应的 `entry` 顺序是：用户消息 → assistant（带工具调用）→ 工具结果 → assistant（最终回答）。

注意：工具结果没有单独的 `message_start` / `message_end` 事件，它由
`tool_finished` 一条事件表示，事件里带结果正文、是否失败和耗时。

## 10. 想改东西时看哪里

| 想改的事 | 打开 |
| --- | --- |
| 提示词、步数上限、温度、保留多少原文 | `agents/*.yaml` 和 `app/agent/config.py` |
| 循环什么时候停、什么时候问钩子 | `app/core/agent_loop.py` |
| 什么时候压缩上下文 | `app/agent/session.py` 里的 `prepare_request`（阈值）和 `finish_turn`（溢出重试） |
| 加一个模型能用的工具 | `app/core/tools/` 新文件 + `app/bootstrap.py` 注册 |
| 改工具怎么执行、怎么处理失败 | `app/core/tool_execution.py` |
| 改截断规则 | `app/core/truncate.py`（以及各工具里的说明文字） |
| 换模型、换密钥、改地址 | `providers.yaml`、`app/llm/config.py` |
| 改超时和重试 | `app/llm/config.py`、`app/llm/litellm.py` |
| 改消息和模型格式之间的转换 | `app/llm/convert.py` |
| 加一种新消息 | `app/core/messages.py`，再处理 `context.py`、`convert.py`、`audit.py`、迁移里的 `entry_kind_check` |
| 改会话的对外操作 | `app/agent/session.py` |
| 改压缩切点 | `app/agent/compaction/prepare.py` |
| 改摘要提示词 | `app/agent/compaction/summarize.py`、`branch.py` |
| 改摘要里的文件清单 | `app/agent/compaction/resources.py` |
| 改模型看到的上下文 | `app/agent/context.py` |
| 改事件怎么翻译、条目什么时候落库 | `app/agent/audit.py` |
| 改租约、代次、写入校验 | `app/store/lease.py`、`lease_postgres.py` |
| 改插话队列 | `app/store/input_postgres.py`、`app/agent/queue.py` |
| 改事件入库和 `run` 表 | `app/store/events_postgres.py`、`sink.py` |
| 改表结构 | `app/store/migrations/` 新增文件 |
| 改崩溃恢复 | `app/agent/reaper.py` |
| 改组装方式 | `app/bootstrap.py` |

## 11. 英文标识符速查

代码里有几个固定的英文取值，读代码时容易混：

| 字段 | 可能的值 | 含义 |
| --- | --- | --- |
| `AssistantMessage.stop_reason` | `stop` / `length` / `tool_use` / `error` / `aborted` | 正常说完 / 撞到输出上限 / 要调工具 / 模型出错 / 被取消 |
| `RunResult.stop_reason` | `completed` / `max_steps` / `error` | 正常结束 / 工具轮用完 / 出错（被取消时不返回结果，直接抛异常） |
| `RunState.status` | `running` / `completed` / `failed` / `cancelled` | 运行状态；由最后一条事件决定 |
| `Entry.kind` | `system` / `user` / `assistant` / `toolResult` / `compactionSummary` / `branchSummary` | 条目种类，必须和消息的 `role` 一致 |
| `InputKind` | `steering` / `follow_up` | 插话 / 追话 |
| `InputStatus` | `queued` / `placed` / `done` / `unanswered` | 排队中 / 已放进某一轮 / 已答复 / 没答复 |
| `InputReason` | `max_steps` / `error` / `aborted` / `run_ended` | 没答复的四种原因 |
| `CompactionReason` | `manual` / `threshold` / `overflow` | 手动 / 超过阈值 / 上下文溢出后重试 |
| `RunEventType` | 见下一段 | 存档事件的种类 |

`RunEventType` 的 14 种，按用途分组：

- 运行：`run_started`、`run_finished`、`run_failed`、`run_cancelled`
- 轮：`turn_start`、`turn_end`
- 消息：`message_start`、`message_delta`、`message_end`
- 工具：`tool_started`、`tool_finished`
- 压缩：`compaction_start`、`compaction_end`
- 队列：`queue_update`

## 12. 几个常见疑问

**为什么一次运行要单独记，而不是只看会话？**
会话是长期内容（模型下次要读的），运行是一次操作的过程记录（出了什么事、花了多少）。
两者回答的问题不同，所以分表存。

**为什么 assistant 消息要等这一轮结束才写？**
因为上下文超长时，程序会丢掉这条失败的回答、压缩后重试。如果先写进条目树，
就得再想办法删掉它。压到轮结束，丢的时候只丢内存里的那一份。

**为什么工具调用要按模型给的顺序一个一个跑？**
结果必须和调用一一对应，顺序也要一致，否则模型会把结果配错。并行会打乱顺序，
所以这里不加并行。

**为什么 `bash` 不声明 `resources`？**
它可能改任何文件，从命令文本推断不出来。宁可摘要里少写，也不写错。

**为什么队列消息要带代次？**
上一场运行没来得及读的消息，不应该被下一场运行当成“用户刚刚说的”继续处理。
代次把消息锁定在写入时的那场运行。

**为什么事件的顺序不能改？**
崩溃恢复靠事件顺序判断“最后一次要求调用工具的回答是哪条”。顺序变了，
恢复就会接错位置。
