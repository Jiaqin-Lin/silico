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
app/agent/registry.py      一个会话一个对象
app/agent/session.py       会话层怎么把这些拼起来（最长，最后读）
app/store/session.py       条目和会话记录的形状
app/store/session_file.py  一个会话一个只追加的 JSONL 文件
app/store/projection.py    条目怎么变成模型看到的消息
app/agent/transcript.py    内存事件怎么变成文件里的 entry
```

---

## 1. 一句话版本

这个程序让模型可以使用工具。它把一次对话变成一场循环：

```
用户说话 → 模型回答（可能要求调用工具）→ 程序执行工具
        → 把工具结果交回模型 → 模型继续回答 → …… → 模型不再要求调用工具
```

在循环之外，它还做三件事：

- 把一个会话存成一个本地的 `.jsonl` 文件，只追加，不改写历史。
- 把对话组织成一棵**树**，可以在旧位置重开一条分支。
- 把运行过程作为**事件**发给界面，但事件本身不落盘。

## 2. 几个基本词

| 中文 | 代码里的名字 | 意思 |
| --- | --- | --- |
| 会话 | `session` / `AgentSession` | 一段持续的对话，一个文件，一个对象。 |
| 智能体 | `AgentConfig` / `AgentCatalog` | 一个 YAML 定义的提示词、工具和步数上限；随版本发布，用户只能选。模型和思考强度由会话选择。 |
| 条目 | `Entry` | 文件里的一行，就是一条消息或一次会话变更，加上“它的上一条是谁”。 |
| 叶子 | `leaf` | 当前分支的末尾，存在内存里；新条目都接在它后面。 |
| 运行 | `run` | 从收到一句话，到给出最终回答的全过程。一次会话可以有很多次运行。 |
| 事件 | `AgentEvent` | 运行过程中发生的每一步，只在进程内分发，不写文件。 |

围绕它们还有六个词：

| 中文 | 代码里的名字 | 意思 |
| --- | --- | --- |
| 插话 | `steering` | 运行中追加的消息，模型在下一步之后会看到。 |
| 追话 | `follow_up` | 本来要停下来了，再追加一轮。 |
| 压缩 | `compaction` | 把旧对话摘要成一段，替换掉原文，省下上下文长度。 |
| 分支摘要 | `branch summary` | 切回旧位置时，把离开的那段对话摘要成一段带回来。 |
| 分支点 | `branch point` | 可以切回去的位置，只能是说完话的 assistant 消息。 |
| 运行锁 | run lock | 一个会话同一时间只允许一场 `say()` / `tree()` / `compact()`。 |

## 3. 一次 `say()` 从头到尾

下面以 `session.say(...)` 为例。所有文件名都可以在仓库里找到。

### 3.1 进入会话层

1. **`AgentSession.say`**（`app/agent/session.py`）
   - 先按会话文件里的 agent id 取这一版的配置。取不到就抛 `UnknownAgent`，
     这时历史仍能读，但不能继续跑。
   - 再拿 run 锁（`asyncio.Lock`）。已经有一场运行就抛 `SessionBusy`，错误里带
     上一场的开始时间。
   - 锁在 `finally` 里释放，没有 TTL：卡住时由调用方 `cancel()` 正在等待的那个任务。

2. **准备这一轮要用的东西**（`AgentSession._prepare`）
   - 加载技能（`app/agent/skills.py`），拼出最终的 system prompt。
   - 从 `AgentConfig` 里选出这次允许使用的工具；有可被模型调用的技能时，
     即使配置里没写，也会自动补上 `read`。
   - `ToolContext.cwd` 用会话文件 header 里的 `cwd`，不是进程的启动目录。

3. **修补文件尾部的半轮工具调用**（`AgentSession._repair_trailing_tool_round`）
   - 只在叶子往回是一轮“要求调用工具”的回答时做。
   - 从叶子往回连续跳过 `toolResult`，看紧挨着的 assistant：对每个没有结果的调用，
     补一条 `is_error=True` 的结果，文本说明工具可能已经执行过。
   - 打开会话、列会话都不做这件事；只有继续对话时才写。

4. **定模型和思考强度**（`get_request_options`，每次请求前）
   - 当前模型：路径上最后一条 `model_change`，否则最后一条 assistant 的 `model`，
     最后 `stream_fn.model`。智能体 YAML 不能固定模型。
   - 当前强度：路径上最后一条 `thinking_level_change`，没有就不传。
   - system prompt 不在这里定，也不写进文件：每次请求前由 `transform_context` 从配置和
     技能清单算，见 §7.11。

5. **读出当前对话**（`prepare_request`，每次请求前）
   - `store.path(session.id)`：从叶子沿 `parent_id` 往上走，拿到这条分支的全部条目。
   - `project()`（`app/store/projection.py`）：如果中间有压缩摘要，用摘要替换掉
     被它覆盖的旧条目；再应用 `context_edit`。
   - `context_messages()`（`app/agent/context.py`）：去掉 system 消息、被中断的回答，
     以及“有工具调用但结果没配齐”的半轮，并把相邻的 user 消息合并成一条。

6. **开始记录**
   - `Transcript`（`app/agent/transcript.py`）订阅 `message_end`，把每条完成的消息
     写成一个 `message` entry，entry id 在这里分配。
   - `Agent` 里的 `record` 监听器累计用量和最后一条回答。

### 3.2 组装内核

7. **定义回调**（`AgentSession._run` 内部的几个函数）
   - `transform_context`：每次请求前重建 system prompt、修掉半轮。
   - `convert_to_llm`：把分支摘要这类自定义消息翻译成模型能读的用户消息。
   - `prepare_request`：每次请求前检查阈值，超了就压缩再发，返回这次要发的上下文。
   - `get_request_options`：每次请求前从路径重算模型和思考强度；没有初始值，
     也不经过上下文钩子，模型参数的唯一来源。
   - `prepare_next_turn`：内核支持，但会话层**故意不接**（原因见 `docs/plan.md`
     §6.1 末尾），留着等问题。
   - `finish_turn`：判断工具轮数是否用完、是否要压缩重试、是否记下错误。
   - `take_steering` / `take_follow_up`：从内存队列里取一条消息。
   - 这些回调就是“内核遇到不知道的事，回头问会话层”的接口。

8. **组装 `Agent`**（`app/core/agent.py`）
   - `AgentOptions` 继承 `AgentLoopConfig`，再加一个 `clock` 和一组初始 `tools`。
   - `Agent` 订阅监听器：`Transcript.handle` 写文件，`record` 累计结果。

9. **`agent.prompt(text)`** 进入 `app/core/agent_loop.py::run_agent_loop`。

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

10. **请求模型**（`AgentSession` 里的 `stream_fn`，实际是 `app/llm/litellm.py::LLMClient`）
    - 收到 `StreamRequest`（消息、工具说明、参数）。
    - 先按模型名的前缀查 `providers.yaml`（`LLMConfig.provider_for`），拿到这个 provider
      自己的 `api_key` 和 `base_url`；前缀不在表里、或者声明的变量是空的，直接抛
      `ConfigError`，请求不会发出去。
    - 逐块读流，每个文本或思考片段回调一次，变成 `message_update` 事件。
    - 返回一条 `AssistantMessage`，`stop_reason` 是下面五种之一：
      `stop`（正常说完）、`length`（撞到输出上限）、`tool_use`（要调工具）、
      `error`（模型侧失败）、`aborted`（被取消）。

11. **执行工具**（`app/core/tool_execution.py`）
    - 模型给的工具调用按它写下的顺序逐个执行，不并行。
    - 每个调用：参数校验 → `before_tool_call` 钩子 → 跑工具（有超时）→
      `after_tool_call` 钩子 → 生成一条 `toolResult` 消息。
    - 失败不会中断运行：参数不合法、工具不存在、超时、抛异常，都变成
      `is_error=True` 的结果，交回给模型。
    - 如果模型的回答因为撞到输出上限而被截断（`stop_reason == "length"`），
      它给的工具调用一律不执行，全部合成“参数可能不完整”的失败结果。

12. **`finish_turn` 决定要不要继续**
    - 工具轮数到了 `max_steps`：结束，并把最终结果记成 `max_steps`。只数工具轮，
      因为只有它会让循环继续下去；模型正常给完答案的那一轮不算，也不会被它砍掉——
      那一轮后面本来就该去取 `follow_up`。
    - 模型报的是“上下文太长”，或者回答被截断但输出还没到上限：压缩一次，
      丢掉失败的回答，重试一次。只重试一次。
    - 丢掉失败的回答靠的不是删除：`Transcript.hide(entry_id)` 追加一条
      `context_edit`，文件里那一行还在，只是不再进模型上下文。
    - 其他错误：记下来，等这一轮结束后收尾。

13. **队列**
    - `steering` 优先：每次只取一条，所以一连串插话不会挤掉模型本来要做的那一轮。
    - 没有工具调用、也没有 steering 时，才看 `follow_up`。
    - 两者都没有，循环结束。
    - 队列是会话对象上的内存 `deque`。每条消息带着当前 run 的 token，`take_*`
      只取当前 token 的消息。

### 3.4 与此同时：写文件

14. **`Transcript` 在旁听**（`app/agent/transcript.py`）
    - 收到 `message_end` 就写一个 `message` entry；entry id 由注入的 `IdSource` 分配。
    - 所有 role 一样：user、assistant、toolResult、system。
    - `message_start` 不分配 id，也不落盘；流式片段只发给界面。
    - 压缩重试要隐藏失败回答时，追加 `context_edit`，不删任何行。

15. **文件写入**（`app/store/session_file.py`）
    - 一次 append 在文件锁里做完：记下 offset → 用当前叶子当 `parent_id` →
      把整行写完 → fsync → 更新叶子。
    - 写失败就 `ftruncate(offset)` + fsync，把这条 entry 从内存里撤掉，抛
      `SessionWriteError`。内存只在写成功后才前进。
    - 文件 IO 放在 `asyncio.to_thread` 里，异步锁保证同一会话的写不交错。

### 3.5 收尾

16. **四种结局**
    - 正常：`RunResult.stop_reason` 是 `completed`。
    - 工具轮用完：`max_steps`。
    - 出错：`error`，带 `error_message`。
    - 被取消：不返回结果，直接抛 `CancelledError`。

17. **收尾**
    - 把这场运行的排队消息收掉：被取走的标成 `done`（正常结束）或 `unanswered`
      （带上停止原因）；没被取走的标成 `unanswered / run_ended`。
    - 队列的历史留在内存里，所以发消息的人在这场运行结束之后还能按 id 查到结局；
      进程重启后就查不到了。
    - 释放 run 锁。
    - 返回 `RunResult`：输出文本、步数、用量、停止原因、本次产生的消息。
      想读整条分支，用 `runtime.store.path(session.id)`。

## 4. 四层结构

```
settings.py                     最底层：只读环境变量

core/                           内核：消息、循环、工具、事件
                                不知道会话文件，不知道 litellm，不知道会话

llm/            store/          模型访问 / 存储
（调模型）      （存会话文件）

agent/                          组合层：会话、注册表、压缩、队列、转录、技能
resources/                      随版本发布的智能体和技能

bootstrap.py                    唯一组装点：把上面全部接起来
```

箭头表示“谁可以依赖谁”：上面依赖下面，下面不能反过来。

三条规则由测试强制（`tests/test_layers.py`，扫描源码里的 import）：

1. `app/core` 不能 import `app.agent`、`app.store`、`app.llm`。
2. `app/store` 不能 import `app.agent`。
3. `app/agent` 不能 import `app.llm.litellm`，只能依赖 `app/core/llm.py` 里的
   `StreamFn` 协议。

另外 `app/store/session_file.py` 是唯一碰会话文件、`flock`、`fsync` 的地方。

为什么这样分：

- **内核能单独测试。** 给 `Agent` 一个假的模型函数和假的订阅者，就能跑完一场对话，
  不需要任何文件。`tests/test_agent.py` 就是这么做的。
- **换模型客户端不影响会话逻辑。** 会话层只认 `StreamFn` 这个协议：给请求、回调片段、
  返回一条消息。具体用哪家服务是 `app/llm` 的事。
- **换存储不影响内核。** 事件、消息的形状在内核里定义；怎么写进文件是 `app/store` 的事。

## 5. 每个文件做什么

### 5.1 `app/core`：内核

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `messages.py` | `Message`、`UserMessage`、`AssistantMessage`、`ToolResultMessage`、`CompactionSummaryMessage`、`BranchSummaryMessage`、`Usage`、`TextContent`、`ImageContent` 等内容块 | 一条消息的完整形状。用户消息和工具结果可以有文字和图片两种块。全部不可变。 |
| `events.py` | `AgentEvent` 的九种事件 | 运行中的流式事件：开始、结束、每轮、每条消息、每次工具执行。 |
| `agent_loop.py` | `run_agent_loop`、`AgentLoopConfig`、`AgentContext`、`TurnContext`、`TurnDecision`、`TurnUpdate` | 真正的一轮一轮的循环。无状态，所有外部问题都通过回调问出去。 |
| `agent.py` | `Agent`、`AgentOptions` | 给循环套一个外壳：把事件分发给订阅者。不保存对话。 |
| `tool_execution.py` | `execute_tool_calls`、`execute_one`、`fail_tool_calls_from_truncated_message`、`complete_tool_rounds` | 调用工具：校验参数、执行钩子、处理超时和异常、保证“每个调用一条结果”。 |
| `truncate.py` | `truncate_head`、`truncate_tail`、`Truncation` | 按行数和字节数截断长文本，不切半行；只报告调用方要用的那几个数。 |
| `llm.py` | `StreamFn` 协议、`StreamRequest`、`StreamOptions`、`ThinkingLevel`、`ModelInfo`、`ModelCatalog` | 内核眼里的“模型”：给请求和回调，返回一条消息；`ModelInfo` 只声明模型能读什么。 |
| `images.py` | `detect_image_mime`、`process_image`、`ImageOk`、`ImageFailed` | 把任意图片字节整理成可内联的 PNG/JPEG/GIF/WebP：格式转换、最长边 2000、base64 4.5MB，并生成给模型看的尺寸提示。 |
| `ids.py` | `IdSource`、`Uuid7Ids`、`new_id` | 生成可按时间排序的 id。测试里可以换成递增 id。 |
| `clock.py` | `Clock`、`SystemClock` | 现在几点、过了多久。测试里可以手动拨表。 |
| `tools/registry.py` | `Tool`、`ToolRegistry`、`ToolContext`、`ToolResult`、`ToolFailure`、`@tool` | 工具的定义方式和注册表。`Tool.resources` 声明它读过/改过哪些文件。 |
| `tools/read.py` | `read` 工具 | 读文本文件，支持 `offset` / `limit`，超长时说明保留了哪些行；读到图片时返回一段说明加一个图片块。 |
| `tools/write.py` | `write` 工具 | 写文件，自动建父目录。 |
| `tools/edit.py` | `edit` 工具 | 按原文精确替换，要求每段原文唯一且不重叠。 |
| `tools/bash.py` | `bash` 工具 | 跑 shell 命令，合并标准输出和错误输出，保留末尾。 |
| `tools/path.py` | `resolve_path` | 把模型写的路径（可能带 `@`、`~`）变成文件系统里的绝对路径。 |

### 5.2 `app/llm`：模型访问

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `litellm.py` | `LLMClient` | `StreamFn` 的实现。先按模型目录查能力和 provider，再调 litellm；支持流式，把异常包成 `stop_reason="error"` 的消息，把思考强度翻成 `reasoning_effort`（`off` 不传）。 |
| `convert.py` | `to_openai_messages`、`from_litellm_response`、`from_litellm_chunks` | 我们的消息和 litellm/OpenAI 形状之间的互转，包括把图片变成 data URL、给纯文本模型换占位符，以及把流式片段拼成一条完整消息。 |
| `estimate.py` | `estimate_message_tokens`、`context_tokens` | 估算 token 数。中文按一字一 token，其他字符按 3.5 字符一 token，图片固定按 4800 字符一张。 |
| `errors.py` | `model_error`、`is_context_overflow` | 从异常里提取状态码和响应体；判断错误是不是“上下文太长”。 |
| `config.py` | `LLMConfig`、`ProviderConfig`、`ModelInfo`、`load_providers`、`load_models`、`model_key` | 请求默认值（温度、超时、重试）、“模型前缀 → 密钥和地址”的 provider 表、允许使用的模型目录，以及查表和报错。 |

### 5.3 `app/store`：存储

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `session.py` | `SessionReader` / `SessionStore` 协议、`Entry` 联合、`SessionHeader`、`SessionRecord` | 会话文件的形状和读写接口；`SessionStore` 是 `SessionReader` 加上全部写操作。 |
| `session_file.py` | `FileSessionStore`、`encode_cwd`、加载与追加的私有函数 | 具体文件操作：一个会话一个 JSONL、`flock`、目录布局、`find` / `list` / `delete`、写失败截断。 |
| `projection.py` | `project_entries`、`project`、`entry_message` | 纯函数：把条目列表折叠成模型实际看到的条目。压缩和 `context_edit` 在这里生效。 |

### 5.4 `app/agent`：组合层

| 文件 | 里面有什么 | 职责 |
| --- | --- | --- |
| `session.py` | `AgentSession`、`RunResult`、`TreeResult`、`SessionBusy`、`NotABranchPoint` | 对外的主入口：`say`、`tree`、`compact`、`steer`、`follow_up`、`set_model`、`set_thinking_level`、`rename`、`subscribe`。负责修复、初始上下文、各个钩子、收尾。 |
| `registry.py` | `SessionRegistry` | 一个会话一个对象，按 `(cwd, session_id)` 复用；`create(agent_id, cwd)` 先查清单，`open` 按文件里的 id 找回配置。 |
| `transcript.py` | `Transcript` | 订阅 `message_end` 写 `message` entry；`hide(entry_id)` 写 `context_edit`；记住最后一条 assistant 的 entry id。 |
| `queue.py` | `InputQueue`、`QueuedInput` | 内存队列：每次只取一条，按 run token 隔离，收尾时标下每一条的下场；一条插话可以带图片。 |
| `prompt.py` | `prepare_attachments`、`user_content` | 在进队列或进 run 之前，把调用方给的图片校验、整理成附件，并把尺寸/格式提示附到文字后面。 |
| `context.py` | `transform_context`、`convert_to_llm`、`compose_system_prompt`、`context_messages` | 决定模型看到什么：system prompt、技能目录、去掉半轮和中断的回答、合并相邻 user 消息。 |
| `config.py` | `AgentConfig`、`load_agent_config` | 读 YAML。`id` 是永久身份，`name` / `description` 给选择界面，`hidden` 只从列表下架；未知字段直接报错。模型和思考强度不在这里。 |
| `catalog.py` | `AgentCatalog`、`AgentSummary`、`UnknownAgent` | 启动时加载随版本发布的 YAML，按 id 查配置；重复或写坏直接启动失败。 |
| `skills.py` | `Skill`、`load_skills`、`find_skill`、`format_skill_block` | 扫描目录里的 Markdown，解析开头的 frontmatter，生成提示词里的技能清单。 |
| `compaction/prepare.py` | `prepare`、`Preparation` | 找切点：从哪条用户消息开始摘要，哪些最近的消息整段保留。 |
| `compaction/summarize.py` | `summarize`、`complete_summary`、`needs_recovery` | 发摘要请求、校验回复、判断一次失败要不要压缩重试。 |
| `compaction/entries.py` | `compaction_entry`、`CompactionResult` | 构造替换旧对话的那条摘要 entry。 |
| `compaction/branch.py` | `collect_branch_entries`、`summarize_branch` | 算出 `tree` 离开了哪些条目，可选地给它们写摘要。 |
| `compaction/serialize.py` | `serialize_conversation` | 把消息串成纯文本，放进摘要请求。 |
| `compaction/resources.py` | `collect_resources`、`format_file_operations` | 问每个工具“这次调用读过/改过什么”，汇总成摘要末尾的文件清单。 |
| `compaction/errors.py` | `CompactionError`、`NothingToCompact`、`NothingToSummarize` | 压缩失败、没有可压缩内容、切回末尾时没有可摘要的分支。 |

### 5.5 其它

| 文件 | 职责 |
| --- | --- |
| `app/settings.py` | `Settings`：从 `.env` 和环境变量读配置，`sessions_path()` 给出会话目录；`models_file` / `providers_file` 定位两张表。 |
| `app/bootstrap.py` | `build_runtime`：打开会话目录，加载内置智能体，组装 `FileSessionStore`、`SessionRegistry`、模型客户端和工具。`Runtime.store` 只以 `SessionReader` 的形式对外，写操作必须经过 `registry`。 |
| `app/resources/agents/` | 随版本发布的智能体定义。 |
| `app/resources/skills/` | 随版本发布的技能文件。 |
| `providers.yaml` | provider 表：每个模型前缀对应哪个环境变量里的密钥、走哪个地址。 |
| `models.yaml` | 模型目录：允许使用的模型，以及每个模型能读 `text` 还是 `image`。 |

## 6. 类和它们的关系

```
调用方
  │  registry.create / registry.open
  ▼
SessionRegistry ──一个会话一个对象──▶ AgentSession
                                        │
                    ┌───────────────────┼───────────────────┐
                    ▼                   ▼                   ▼
              SessionStore         InputQueue          Transcript
              （会话文件）          （内存队列）         （message_end）
                    │
                    ▼
             FileSessionStore
             （JSONL + flock）

AgentSession 还创建一个 Agent：

  Agent ──AgentEvent──▶ 界面订阅者（subscribe）
    │    └────────────▶ Transcript ──Entry──▶ FileSessionStore
    │
    └──run_agent_loop──▶ StreamFn（模型）
                     └──▶ execute_tool_calls ──▶ Tool（read/write/edit/bash）
```

几条容易记的关系：

- `SessionRegistry` 是唯一把 `(cwd, session_id)` 变成会话对象的地方；同一个对象只建一次。
- `AgentSession` 是唯一同时认识会话文件、队列、模型、工具和转录的地方。
- `Agent` 只认识内核里的东西：消息、工具、`StreamFn`、回调。它不认识任何 store。
- `Transcript` 是唯一把 `AgentEvent` 写成 entry 的地方。
- `FileSessionStore` 是唯一碰文件、`flock`、`fsync` 的地方。

## 7. 几个关键机制

### 7.1 会话是一棵树

每条 `Entry` 有 `parent_id`，store 在内存里记着一个 `leaf_id` 指向当前位置。
从叶子沿 `parent_id` 往上走，就是“当前分支”。

```
user: 问题 A
  └─ assistant: 回答 A1
       ├─ user: 追问 B
       │    └─ assistant: 回答 B1      ← leaf 在这里时，
       └─ user: 追问 C                   path() 返回 A → A1 → B → B1
            └─ assistant: 回答 C1
```

`tree` 做三件事：把内存里的叶子移到旧条目、可选地在新位置上方写一条分支摘要、
从新位置继续跑。旧分支不会被删除，只是不再位于叶子的上游。文件里没有任何“当前位置”
字段；打开时取最后一条解析成功的 entry 当叶子，这正是崩溃前最后一个动作的落点。

### 7.2 投影：压缩之后模型看到什么

压缩会写一条 `CompactionEntry`，里面记着 `first_kept_entry_id`（从哪条开始保留原文）。
文件里的旧条目一条都没删。

`project_entries` 的做法：找到最新的那条压缩 entry，把“摘要 + 从 `first_kept_entry_id`
到摘要之前的条目 + 摘要之后的条目”按顺序拼起来，再应用 `context_edit`。
模型只看到这个结果，看不到被摘要掉的原文。

这样设计的好处：原文还在，可以事后查；压缩只影响“发给模型的内容”。

### 7.3 一种事件

| | `AgentEvent`（`core/events.py`） |
| --- | --- |
| 存在哪 | 只在内存 |
| 谁产生 | 循环 |
| 谁消费 | 界面订阅者；`Transcript` 只关心 `message_end` |
| 有没有落盘 | 没有 |
| 有哪些 | 开始/结束、每轮、每条消息、工具开始/结束 |

事件不落盘有两个原因：一是文件里应该只有界面看到的内容；二是运行过程可以随时丢，
崩溃恢复只依赖文件尾部的那几条 entry，不依赖事件顺序。

### 7.4 两把锁

问题：两个窗口同时跑同一个会话，或者两个进程同时打开同一个文件，会互相覆盖。

- **run 锁**（`asyncio.Lock`）：`say` / `tree` / `compact` 全程持有；拿不到抛
  `SessionBusy`。没有 TTL，模型客户端自带请求超时，卡住时调用方 `cancel()` 正在等
  待的那个任务。
- **文件锁**（`fcntl.flock`，非阻塞）：`FileSessionStore` 打开文件时持有，直到 `close`。
  第二个进程打开同一个文件抛 `SessionLocked`，不读也不写。
- **append 锁**（每个会话一个 `asyncio.Lock`）：包住一次完整的 append，也包住
  `set_leaf`；叶子只在锁里读写。

顺序固定为 run 锁 → 文件锁，不要反过来。

### 7.5 插话队列

两种消息：

- `steering`：模型正在干活，你希望它下一步之后就看到这句话。
- `follow_up`：模型本来要停了，你希望它再多做一轮。

队列在会话对象的内存里，不在文件里。因此：

- 只能给本进程正在跑的会话插话。
- 每条消息带着写入时的 run token，只会交给那一场运行。
- 每次轮询只取一条：连续几条插话会分散到连续的几轮里，而不是一次全塞进去，
  让模型跳过本来要做的那一轮。

每条消息还记着自己的下场，所以发消息的人不用猜：

| `status` | 含义 |
| --- | --- |
| `queued` | 还在等，没人取 |
| `placed` | 已经放进某一轮，模型看过或即将看到 |
| `done` | 那场运行正常结束 |
| `unanswered` | 没有拿到回答，`reason` 说明为什么 |

`reason` 有四种：`max_steps`（工具轮用完了）、`error`（模型或运行失败）、
`aborted`（被取消）、`run_ended`（取到之前运行就结束了）。

`steer()` / `follow_up()` 返回这个 id，`AgentSession.input_state()` 拿它查。
`input_state()` 只在本进程有效：进程重启后旧的 id 查不到，抛 `UnknownInput`。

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

压缩重试丢掉失败回答时，写的是 `context_edit`，不是删除。下一次 `project_entries`
会把目标 entry 去掉，文件本身仍然只追加。

代码：`app/agent/compaction/` 下的 `prepare.py`、`summarize.py`、`entries.py`，
加上 `AgentSession._compact` 和 `compact_threshold`。

### 7.7 分支摘要

`tree(..., summarize=True)` 时：

1. 算出“当前分支有、目标分支没有”的条目（`collect_branch_entries`）。
2. 从新到旧保留到 token 预算用完为止；工具结果不收，因为工具调用本身已经说明了做了什么。
3. 发一次摘要请求。格式和压缩摘要接近（目标、约束、进展、决定、下一步），
   但提示词不同，摘要前面还会加一段“用户之前探索过另一条分支”的说明。
4. 把摘要写成一条 `branch_summary` entry，它的 `parent_id` 是新的叶子。
5. 下一次请求时，`convert_to_llm` 把它渲染成一段用户消息。

默认不摘要（`summarize=False`），因为摘要要花钱调模型。摘要失败也不影响切换：
`TreeResult.summary_error` 会带回原因，对话照常继续。

只能在**说完话的 assistant 消息**上切；用户消息、带 `tool_calls` 的回答、工具结果都会抛
`NotABranchPoint`，而且在动叶子之前就拒绝，拒绝后会话原封不动。

如果目标就是当前分支的末尾，那么“离开的分支”是空的，此时 `summarize=True` 会抛
`NothingToSummarize`（和手动压缩空了抛 `NothingToCompact` 对称），叶子不挪、不花模型调用；
这种情形本来也只需要 `say()`。

### 7.8 崩溃修复

进程可能在对话跑到一半时死掉。文件里会留下：一条要求调用工具的回答，以及可能没配齐的
工具结果。

下一次 `say()` 开始时（调用模型之前）做一次修复：

1. 从叶子往回跳过连续的 `toolResult`，看紧挨着的那条 `message`。
2. 如果它是 `stop_reason == "tool_use"`，找出 `tool_calls` 里没有对应结果的调用。
3. 给每个缺失的调用补一条 `is_error=True` 的结果，文本说明工具可能已经执行过。
4. 结果和真实结果一样落盘，只补这一次。

尾部是别的 entry（`model_change`、`session_info`、`context_edit` 等）就不补；
`aborted` / `error` / `length` 的 assistant 也不补。打开会话只读历史，什么也不补。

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

技能是带 frontmatter 的 Markdown 文件（`SKILL.md` 或普通 `.md`），放在
`app/resources/skills/` 里，随版本发布。加载后：

- 技能的名字和描述进入 system prompt 的技能清单，模型知道有哪些技能可用。
- 模型可以用 `read` 工具自己打开技能文件。
- 调用方也可以在 `say(..., skill="名字")` 里指定，把技能正文直接拼进这条消息。

`disable-model-invocation: true` 的技能不会出现在清单里，只能由调用方指定。
技能目录不是用户目录：用户不能加、不能改；要换内容就发新版。

### 7.11 上下文组装

模型看到的消息不是文件里原样的一份。经过三步：

1. 每次请求前，`prepare_request` 从文件 `project`，再跑 `context_messages`：
   去掉 system 消息、被中断的回答，调用 `complete_tool_rounds` 丢掉“有调用没结果”
   的半轮，再把相邻的 user 消息合并成一条（Anthropic 要求 user/assistant 交替）。
2. 每次请求前，`transform_context`：重新放一条 system 消息在最前面（内容来自配置和
   技能清单，不是从文件读的），再修一次半轮。
3. 每次请求前，`convert_to_llm`：把 `BranchSummaryMessage` 渲染成用户消息，
   其他消息原样通过。

system prompt 不落盘：它每次都从配置和技能清单重建，所以改了配置或换了发布版本，
下一次请求就生效。旧文件里可能还留着早期版本写下的 system `message` entry，它们只会被
`context_messages` 过滤掉，不参与请求，也不会被改写。

### 7.12 错误分三层

| 层 | 例子 | 怎么处理 |
| --- | --- | --- |
| 工具 | 文件不存在、命令返回非零、超时 | 变成 `is_error=True` 的工具结果，模型看到后自己决定怎么办 |
| 模型 | 服务返回错误、输出被截断、被取消 | 记在 `stop_reason` 里，不抛异常；会话层决定重试还是收尾 |
| 基础设施 | 文件写失败、文件被另一个进程占用 | 往上抛；写失败时 store 先截断回原 offset，再抛 `SessionWriteError` |

## 8. 文件里有什么

一个会话一个 `.jsonl` 文件，放在
`~/.reuben-agent/sessions/<编码后的 cwd>/<UTC 时间>_<会话 id>.jsonl`。

第一行是 header：

| 字段 | 用途 |
| --- | --- |
| `type` | 必须是 `session`，用来确认第一行不是 entry |
| `version` | 文件格式版本。新文件写 `3`；读取仍接受 `1`、`2` 和 `3`，`> 3` 拒绝打开 |
| `id` | 会话 id，查找会话时以它为准 |
| `timestamp` | 创建时间，UTC |
| `cwd` | 工具解析相对路径、界面显示、按目录列会话都用它 |
| `agent` | 创建这个会话的智能体 id；重开时靠它找回配置 |

之后一行一条 entry。公共字段是 `type`、`id`、`parent_id`、`timestamp`。

| `type` | 额外字段 | 投影成 |
| --- | --- | --- |
| `message` | `message` | 原消息 |
| `compaction` | `summary`、`first_kept_entry_id`、`tokens_before`、`tokens_after`、`reason`、`read_files`、`modified_files` | `CompactionSummaryMessage` |
| `branch_summary` | `summary`、`from_id`、`read_files`、`modified_files` | `BranchSummaryMessage` |
| `model_change` | `model` | 不进上下文；决定下一次请求用的模型 |
| `thinking_level_change` | `level` | 不进上下文；决定下一次请求的思考强度 |
| `session_info` | `name` | 不进上下文；列表和界面用 |
| `context_edit` | `target_id`、`replacement` | 隐藏目标 entry（v1 只支持 `null`） |

几条文件规则：

- `compaction` 的 `tokens_before` / `tokens_after` 只算对话消息（不含系统提示词和工具
  定义），和阈值判断的 `context_tokens` 不是同一个口径；两个都是估算，不是 provider
  报的用量。
- 只追加。删除、替换、改名都表示成新的 entry。
- 一行解析不了（JSON 坏、缺字段、类型不认识）就跳过并记 warning。
- `id` 重复时保留先出现的那条，后面的丢弃并记 warning。
- 末尾缺 `\n` 时补一个，不改写已有字节。
- 写失败截断回 append 之前的 offset，半行不会留在文件里。
- 文件路径上的目录被删了，工具自己报错；会话仍然能打开看历史。

`version 2` 与 `1` 的区别是消息里的 `content` 可以是内容块列表（文字和图片），
不再只是字符串。图片的 base64 直接内联在 message entry 里，没有单独的图片目录；
旧文件不用迁移，header 不改写，仍按旧版本读取；新消息照常追加。

`version 3` 给 `compaction` entry 加了 `tokens_after` 和 `reason`（`manual` /
`threshold` / `overflow`）：这两个字段只给读文件的人看，不投影成消息，旧文件里没有
它们就读成 `None`，不猜。

内存里的 `Content` 只有一种形状（`list[ContentBlock]`）：读到旧版本写下的字符串
`content` 时，`session_file` 把它升级成一个 `TextContent`；新写的永远是块列表。
所以文件里两种形状都可能出现，代码里只有一种。

格式的完整说明见 [`docs/local-runtime.md`](local-runtime.md) §5、§6。

## 9. 一次运行大致写下什么

假设模型调用了一次工具，然后给出最终回答。文件里的 entry 顺序是：

```
system      （配置变化时才有）
user        "帮我看一下 README"
assistant   要求调用 read
toolResult  read 的结果
assistant   最终回答
```

界面收到的事件顺序是：

```
1  agent_start
2  message_start     用户消息
3  message_end       用户消息
4  turn_start        第 1 轮
5  message_start     assistant
6  message_update   流式片段（每个片段一条）
7  message_end       assistant 的完整内容
8  tool_execution_start
9  tool_execution_end
10 message_end       工具结果（和普通消息一样落盘）
11 turn_end          第 1 轮结束
12 turn_start        第 2 轮
13 message_start     assistant
14 message_update...
15 message_end       assistant 的最终回答
16 turn_end          第 2 轮结束
17 agent_end
```

`message_end` 是 `Transcript` 写文件的时刻，所以文件里的顺序和界面看到的顺序一致。
工具结果也有一条 `message_end`（由 `core/tool_execution.py` 发出），所以它在文件里
就是一条普通的 `message` entry（见 `tests/test_transcript.py`）。

## 10. 想改东西时看哪里

| 想改的事 | 打开 |
| --- | --- |
| 提示词、步数上限、温度、保留多少原文 | `app/resources/agents/*.yaml` 和 `app/agent/config.py` |
| 循环什么时候停、什么时候问钩子 | `app/core/agent_loop.py` |
| 什么时候压缩上下文 | `app/agent/session.py` 里的 `prepare_request`（阈值）和 `finish_turn`（溢出重试） |
| 加一个模型能用的工具 | `app/core/tools/` 新文件 + `app/bootstrap.py` 注册 |
| 改工具怎么执行、怎么处理失败 | `app/core/tool_execution.py` |
| 改截断规则 | `app/core/truncate.py`（以及各工具里的说明文字） |
| 换模型、换密钥、改地址 | `models.yaml`、`providers.yaml`、`app/llm/config.py` |
| 改图片格式、尺寸上限、非视觉模型的占位文字 | `app/core/images.py`、`app/llm/convert.py` |
| 改超时和重试 | `app/llm/config.py`、`app/llm/litellm.py` |
| 改消息和模型格式之间的转换 | `app/llm/convert.py` |
| 加一种新 entry 类型 | `app/store/session.py`，再处理 `projection.py`、`session_file.py`、`context.py` |
| 改会话的对外操作 | `app/agent/session.py` |
| 改会话查找、对象复用 | `app/agent/registry.py` |
| 改会话文件格式、加载、锁 | `app/store/session_file.py` |
| 改消息什么时候落盘 | `app/agent/transcript.py` |
| 改压缩切点 | `app/agent/compaction/prepare.py` |
| 改摘要提示词 | `app/agent/compaction/summarize.py`、`branch.py` |
| 改摘要里的文件清单 | `app/agent/compaction/resources.py` |
| 改模型看到的上下文 | `app/agent/context.py` |
| 改插话队列 | `app/agent/queue.py` |
| 改组装方式 | `app/bootstrap.py` |

## 11. 英文标识符速查

代码里有几个固定的英文取值，读代码时容易混：

| 字段 | 可能的值 | 含义 |
| --- | --- | --- |
| `AssistantMessage.stop_reason` | `stop` / `length` / `tool_use` / `error` / `aborted` | 正常说完 / 撞到输出上限 / 要调工具 / 模型出错 / 被取消 |
| `RunResult.stop_reason` | `completed` / `max_steps` / `error` | 正常结束 / 工具轮用完 / 出错 |
| `Entry.type` | `message` / `compaction` / `branch_summary` / `model_change` / `thinking_level_change` / `session_info` / `context_edit` | 文件里的条目种类 |
| `Message.role` | `system` / `user` / `assistant` / `toolResult` / `compactionSummary` / `branchSummary` | 消息种类；`message` entry 才有 |
| `InputKind` | `steering` / `follow_up` | 插话 / 追话 |
| `InputStatus` | `queued` / `placed` / `done` / `unanswered` | 排队中 / 已放进某一轮 / 已答复 / 没答复 |
| `InputReason` | `max_steps` / `error` / `aborted` / `run_ended` | 没答复的四种原因 |
| `CompactionReason` | `manual` / `threshold` / `overflow` | 手动 / 超过阈值 / 上下文溢出后重试 |
| `ThinkingLevel` | `off` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max` | 思考强度；`off` 不传推理参数 |

## 12. 几个常见疑问

**为什么一个会话一个文件，而不是一个数据库？**
本地单进程的桌面端不需要跨进程查询和事务；文件就是界面看到的历史，复制、备份、肉眼查
都更直接。跨进程互斥由文件锁提供，不引入外部服务。

**为什么只追加，不删除失败的回答？**
同步和崩溃恢复都只需要按行处理。删除意味着重写文件，重写到一半断电就会同时丢掉旧内容
和新内容。失败的回答用 `context_edit` 移出上下文，原文仍然可查。

**为什么 assistant 消息在 `message_end` 就写？**
界面看到什么，文件里就有什么。压缩重试要丢掉失败的回答时，写一条 `context_edit`，
不删已经写下的行。

**为什么工具调用要按模型给的顺序一个一个跑？**
结果必须和调用一一对应，顺序也要一致，否则模型会把结果配错。并行会打乱顺序，
所以这里不加并行。

**为什么 `bash` 不声明 `resources`？**
它可能改任何文件，从命令文本推断不出来。宁可摘要里少写，也不写错。

**为什么队列消息要带 run token？**
上一场运行没来得及读的消息，不应该被下一场运行当成“用户刚刚说的”继续处理。
token 把消息锁定在写入时的那场运行。

**为什么 `tree` 只改内存里的叶子？**
叶子是“下一次写接在哪里”的指针，不是历史事实。下一次 `say()` 写下的 entry 会把新路径
固定到文件里；在这之前崩溃，重新打开时叶子会回到最后一条成功的 entry，这正是崩溃前
最后落盘的位置。

**为什么事件不落盘？**
界面只需要实时显示，事后要查的是对话本身。把事件也存下来会引入第二套需要同步的格式，
而且崩溃修复只需要看文件尾部。
