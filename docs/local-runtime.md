# 本地运行时改造方案

> 行为基准：pi 的 `packages/coding-agent/src/core/session-manager.ts` 和
> `packages/coding-agent/src/core/agent-session.ts`。本文件没写到的细节，去 pi 里找同样的
> 做法；只有 §9 列出的差异是有意的。文件字段用 snake_case，其余语义与 pi 一致。

## 1. 目标

产品形态：以本地 Agent Runtime 为核心的科研桌面助手。云端只负责模型和账号；
智能体和技能随客户端版本发布。

本地这一层不连数据库。存储从 PostgreSQL 换成会话文件,删掉 run 表、事件表、租约表、
队列表和它们的代码。改完以后，启动这个程序不需要任何外部服务。

不做已有数据库的迁移：旧库直接删掉，会话从文件重新开始。

## 2. 原则

- **pi 优先。** 一个问题如果 pi 已经处理过，照 pi 的做法；本文件只写我们额外的约束和
  有意的差异。讨论"应该怎么做"之前先看 pi 的 `session-manager.ts`。
- **本地单进程。** 桌面端只跑一个进程，多窗口共用它；同一个会话在同一时刻只允许一场 run。
  跨进程由文件锁挡住，不做分布式协调。
- **一场 run 就是一次 `say()`。** `say(text)` 发一条用户消息并跑完整个模型循环；
  会话创建时已经选好智能体，之后不再由调用方传配置。`tree()` 结尾也走它。本文件说
  “下一次 run”时，等同“下一次 `say()`”；打开、列会话、`compact()` 都不算 run。
- **只追加。** 文件里的历史不改写。删除、替换、改名都表示成新的 entry
  （`context_edit`、`compaction`、`session_info`），这样同步和崩溃恢复都只需要按行处理。
- **事件不落盘。** 运行过程只发进程内的 `AgentEvent`，界面订阅它；没有第二套持久事件。
- **代码规则按 `AGENTS.md`。** 一个概念一个文件、导出函数有 docstring、状态用带标签的
  联合、不复制粘贴、时间和 id 从注入的 `Clock` / `IdSource` 取。

## 3. 最终决策

| # | 决策点 | 做法 | pi 怎么做 | 为什么 |
| --- | --- | --- | --- | --- |
| 1 | 会话存储 | 一个会话一个 `.jsonl`，只追加 | 同 | 文件里就是界面看到的 |
| 2 | 文件位置 | `~/.reuben-agent/sessions/<cwd 目录>/<时间>_<id>.jsonl` | 同（`.pi/agent/sessions/`） | 窗口在哪个目录工作，会话就属于哪个目录 |
| 3 | header 里的 `cwd` | 存真实绝对路径 | 同 | 工具解析相对路径、界面显示、按目录列会话都要用它；目录名不能反解 |
| 4 | 叶子 | 内存保存；打开时取最后一条解析成功的 entry | 同 | — |
| 5 | 坏行 | 跳过并记 warning；未知 entry 类型、重复 id 同样处理 | 跳过，不提示 | 单写者下只该有尾部半行；warning 用来发现前提被破坏 |
| 6 | 尾部半行 | 打开时补一个 `\n`，不改写已有字节 | 同 | 让下一次写从新行开始 |
| 7 | 打开 | 不写 entry、不调模型 | 同 | 打开只读历史，不产生新内容 |
| 8 | 半轮工具结果 | 进程内 abort 不补，整轮不进上下文；崩溃后下一次 `say()` 开始时（这一轮还在文件尾部才补）补 `is_error` 结果 | 崩溃不处理 | 崩溃时不知道哪些工具已经跑过，补结果免得模型重做 |
| 9 | 连续 user 消息 | 构建上下文时合并成一条 | 不处理 | Anthropic 要求 user/assistant 交替 |
| 10 | assistant 落盘 | `message_end` 时立即写 | 同 | 界面看到什么，文件里就有什么 |
| 11 | 压缩重试 | 追加 `context_edit`，`replacement: null` | 同 | 只能追加，不能删已经写下的失败回答 |
| 12 | 模型和用量 | 存在每条 `AssistantMessage` 上 | 同 | 不用重复记 |
| 13 | 模型切换 | `model_change` entry；下一次请求生效 | 同 | 可以在没有消息的情况下换模型 |
| 14 | 思考强度 | `thinking_level_change` entry；下一次请求生效 | 同 | 级别取值和 pi 一致；`off` 表示不传推理参数 |
| 15 | system prompt | 不落盘；每次请求前按配置和技能清单算 | 存 system message | 请求里的 prompt 永远是最新配置；旧文件里的 system entry 当历史忽略 |
| 16 | entry 类型 | `message`、`compaction`、`branch_summary`、`model_change`、`thinking_level_change`、`session_info`、`context_edit` | 还多 `usage`、`label`、`custom`、`custom_message` | 界面没用到；加类型之前先有消费者 |
| 17 | 当前模型和强度 | 模型：最后一条 `model_change`，否则最后一条 assistant 的 `model`，否则 `stream_fn.model`；强度：最后一条 `thinking_level_change`，否则不传 | 同 | 不重复存；智能体 YAML 不能固定它们 |
| 18 | run 记录 | 不落盘；`run_id` 只在内存，进日志和界面 | 没有 run 概念 | 保留是为了把一次运行串起来 |
| 19 | 事件 | 不落盘；`AgentEvent` 只在进程内分发 | 同 | — |
| 20 | steer / follow_up | 内存队列，按 run token 隔离 | 同 | — |
| 21 | 多窗口 | 一个常驻进程；一个会话一个对象 + run 锁 + 文件 flock | 单进程单会话，无锁 | 桌面端多窗口共用一个进程 |
| 22 | 写失败 | 回到写之前记下的 offset、内存条目不前进、抛异常 | 只回滚内存 | 半行会让下一条并进坏行 |
| 23 | 崩溃后的修复时机 | 下一次 `say()` 开始时、调用模型之前补（见 §6）；打开和列会话都不补 | 没有 | 补结果要写 entry，只有继续对话时才写；打开只读历史 |
| 24 | session id | runtime 用 `IdSource` 生成（默认 UUIDv7），调用方从 `session.id` 拿 | 同 | 不会和路径冲突，也不会重复 |
| 25 | 会话查找 | 只在当前工作区的目录里按 header 的 `id` 找，取第一份 | 同 | 会话属于工作区；不跨目录找 |

## 4. 命名：fork 改成 tree

pi 里 `/fork` 是新建一个会话文件，`/tree` 是在同一个文件里换分支。我们做的是后者，所以
名字必须区分开，否则以后讨论"fork 一下"会指两件事。

| 现在 | 改成 |
| --- | --- |
| `AgentSession.fork(...)` | `AgentSession.tree(...)` |
| `ForkResult` | `TreeResult` |
| `CannotFork` | `NotABranchPoint` |
| `_require_forkable` | `_require_branch_point` |
| 报错里的 "a fork starts below" | "a tree starts below" |
| `tests/test_fork_summary.py` | `tests/test_tree.py` |
| 文档和 README 里的"fork" | "tree"或"回到某个节点" |

不改的：`branch_summary` entry 类型、`BranchSummaryMessage` 的 role、`summarize_branch`、
`collect_branch_entries`、`tests/test_compaction_branch.py`。这些说的是"分支"这个数据结构，
不是命令名。

`AgentSession` 是"一个会话一个对象"，所以方法里不带 `session_id`：

```text
AgentSession.tree(*, from_entry_id, text, skill=None,
                  summarize=False, summary_instructions=None) -> TreeResult
```

`tree` 只把内存里的叶子移到 `from_entry_id`；不写文件。`summarize=True` 时在下一次 run
之前追加一条 `branch_summary`，它的 `parent_id` 是新叶子。

## 5. 文件格式

### 5.1 header

第一行是 header：

```json
{"type":"session","version":3,"id":"01a1dda0-9b73-74b2-9e64-ec90c7a7a1c0","timestamp":"2026-11-15T05:14:12.724Z","cwd":"/Users/reuben/Documents/科研","agent":"example"}
```

| 字段 | 用途 |
| --- | --- |
| `type` | 加载时确认第一行是 header，不是 entry |
| `version` | 文件格式版本。新文件写 `3`；读取接受 `1`、`2` 和 `3`，`> 3` 抛 `IncompatibleSession`，缺了当文件损坏 |
| `id` | 会话 id，查找会话时以它为准 |
| `timestamp` | 创建时间，UTC |
| `cwd` | 工具解析相对路径、界面显示、按目录列会话都要用。目录名不能反解，所以单独存 |
| `agent` | 创建这个会话的智能体 id；重开时靠它找回这一版的配置 |

pi 的 header 多一个 `parentSession`，用于 `/fork` 生成新会话文件时记录来源。我们不在 fork 时
建新文件，不需要这个字段。

### 5.2 entry

之后一行一条 entry。公共字段是 `type`、`id`、`parent_id`、`timestamp`。

| `type` | 额外字段 | 投影成 |
| --- | --- | --- |
| `message` | `message`（现有的消息结构） | 原消息 |
| `compaction` | `summary`、`first_kept_entry_id`、`tokens_before`、`tokens_after`、`reason`、`read_files`、`modified_files` | `CompactionSummaryMessage` |
| `branch_summary` | `summary`、`from_id`、`read_files`、`modified_files` | `BranchSummaryMessage` |
| `model_change` | `model` | 不进上下文；决定下一次请求用的模型 |
| `thinking_level_change` | `level` | 不进上下文；决定下一次请求的思考强度 |
| `session_info` | `name` | 不进上下文；列表和界面用 |
| `context_edit` | `target_id`、`replacement` | 隐藏或替换目标 entry |

entry 的 `type` 和消息的 `role` 是两套词：`compaction` / `branch_summary` 是文件里的 entry
类型，投影出来的消息 role 仍然是 `compactionSummary` / `branchSummary`（和 pi 一致），
所以 `core/messages.py` 里的 `Message` 联合不用改。

**message**：

```json
{"type":"message","id":"a1","parent_id":"u1","timestamp":"...","message":{"role":"assistant","content":[{"type":"text","text":"..."}],"model":"claude-sonnet-4","usage":{},"stop_reason":"stop"}}
```

`user` 和 `toolResult` 的 `message.content` 永远是内容块列表，纯文字也是一块：

```json
{"role":"user","content":[{"type":"text","text":"这张图里有什么？"},{"type":"image","data":"iVBORw0KGgo...","mime_type":"image/png"}]}
```

`version 1` 和 `2` 里纯文字消息写的是字符串（`"content":"..."`）；读进来时
`session_file` 把它升级成一个 `TextContent`，所以内存里只有块列表一种形状。新写的
一律是块列表，旧程序读新文件也合法（它的联合两种都收），所以不用升版本号。图片的 base64 内联在这个字段里，没有单独的图片
目录；写文件、读文件、投影和发送走的是同一份数据，不会出现“文件里有、界面没看到”的
第二套记录。压缩摘要的序列化只取文字块，图片不会进摘要请求。

`version 3` 给 `compaction` 加了 `tokens_after` 和 `reason`（`manual` / `threshold` /
`overflow`），只给读文件的人看，不投影成消息；没有它们的旧条目读成 `None`，不猜。

**compaction**：`first_kept_entry_id` 指向开始保留原文的那条。

```json
{"type":"compaction","id":"c1","parent_id":"a3","timestamp":"...","summary":"...","first_kept_entry_id":"u2","tokens_before":120000,"tokens_after":2100,"reason":"threshold","read_files":[],"modified_files":[]}
```

`tokens_before` 和 `tokens_after` 只算对话消息（`conversation_tokens`），不含系统提示词和
工具定义，和阈值判断用的 `context_tokens` 不是同一个口径；两个都是估算，不是 provider
报的用量。

**branch_summary**：

```json
{"type":"branch_summary","id":"b1","parent_id":"a2","timestamp":"...","summary":"...","from_id":"a9","read_files":[],"modified_files":[]}
```

**model_change**：只存模型名，provider 由模型前缀查 `providers.yaml`。

```json
{"type":"model_change","id":"m1","parent_id":"a2","timestamp":"...","model":"anthropic/claude-sonnet-4"}
```

**thinking_level_change**：取值和 pi 一致，`off` / `minimal` / `low` / `medium` / `high` /
`xhigh` / `max`。

```json
{"type":"thinking_level_change","id":"t1","parent_id":"m1","timestamp":"...","level":"high"}
```

**session_info**：会话改名；以路径上最后一条为准。

```json
{"type":"session_info","id":"s1","parent_id":"a2","timestamp":"...","name":"文献综述"}
```

**context_edit**：标记某条 entry 不进模型上下文。v1 只允许 `replacement: null`（整条跳过）；
写入非 `null` 直接报错，字段留给以后的消息编辑。

```json
{"type":"context_edit","id":"e1","parent_id":"a4","timestamp":"...","target_id":"a3","replacement":null}
```

`context_edit` 只能指向路径上的一条 `message` entry。指向别的类型、或者目标不在路径上，
加载时忽略并记 warning。

### 5.3 文件和目录命名

- 会话目录：`--<cwd 去掉开头的 /，把 / \ : 换成 ->--`，例如
  `/Users/reuben/科研` → `--Users-reuben-科研--`。编码后超过 180 字节时，取前 80 字节的
  slug 加 `-<sha256(cwd)[:8]>`，防止撞上文件名 255 字节上限。`cwd="/"` 用 `--root--`。
- 会话文件：`<YYYYMMDDTHHMMSSmmmZ>_<id>.jsonl`，时间用 UTC，可排序且不含 `:`。
  文件名里的 id 只是给人看的索引；查找会话在它所属的 cwd 目录里读 header。
- 会话 id 和 entry id 都由 `IdSource` 生成（默认 UUIDv7），调用方不传。文件名用生成的
  会话 id，所以不存在路径注入；测试注入 `SequenceIds` 拿固定 id。

## 6. 加载、写入、并发

这一节有三种不同的问题，不要混在一起：

| 问题 | 对应条目 | 什么时候发生 |
| --- | --- | --- |
| 文件里有读不懂的行，或者末尾少一个换行 | #5、#6 | 打开时 |
| 这一次 append 自己只写了一半 | #22 | 写失败时 |
| 文件都读得出来，但一次工具调用没写结果 | #8、#23 | 下一次 `say()` 开始时 |

前两种是文件完整性，第三种是对话完整性。

### 加载

1. 打开文件，拿独占文件锁（`fcntl.flock`，非阻塞）。拿不到说明另一个进程在用，抛
   `SessionLocked`，不读也不写。
2. 第一行必须是合法的 session header：`type` 是 `session`、`id` 是字符串、`version` 是
   `1`、`2` 或 `3`、`cwd` 是绝对路径。`version > 3` 抛 `IncompatibleSession`；缺字段或不是 header 抛
   `BrokenSession`。
3. 逐行解析。空行跳过；JSON 坏了、缺 `type` / `id`、`type` 不认识，跳过并记一条 warning。
   `id` 重复时保留先出现的那条，后面的丢弃并记 warning。
4. 最后一条被接受的 entry 就是叶子。
5. 从叶子沿 `parent_id` 往上走；遇到找不到的 `parent_id` 就停在那里，记 warning。断点之前
   的历史不参与上下文，新 append 仍然接在叶子上，所以断点之后的新内容看得见。这是 pi
   的行为：坏掉的前提只影响断点之前的内容。
6. 如果文件最后一个字节不是 `\n`，追加一个 `\n`。不改写任何已有字节。
7. 打开不写 entry、不调模型。

### 写入

8. 第一次写：`mkdir -p` 建目录，用 `open(..., "wx")` 建文件，一次写 header 和新 entry，
   fsync。文件已存在就报 `SessionWriteError`，不覆盖已有内容（id 由 `IdSource` 生成，
   正常不会撞名；撞上说明前提被破坏）。
9. `append` 在文件锁里一次做完：记下当前 offset → 用当前叶子当 `parent_id` → 把整行
   写完 → fsync → 更新叶子。`parent_id` 永远由 store 在锁里填，调用方传什么都不算。
10. 写失败：`ftruncate(offset)` + fsync，把这条 entry 从内存里移除、`leaf` 退回写之前
    那条，抛 `SessionWriteError`。内存里的条目列表和 `leaf` 只在写成功后才前进。
    不截断的话，下一条会接在半行后面，重载时两条一起变成坏行。
11. `message_end` 时写这条消息，所有 role 一样；entry id 在这里分配。`message_start`
    不分配 id，也不落盘。
12. 非消息 entry 也走同一把文件锁：`set_model` / `rename` 直接 append；
    `context_edit` 由 `finish_turn` 在压缩重试前 append。
13. 文件 IO（读、写、fsync）放到 `asyncio.to_thread` 里执行；文件锁仍在事件循环里持有，
    保证同一会话的写不交错。
14. 一行的字节数不设上限，但工具输出已经在各自文件里截断过，所以 entry 不会无限大。
    文件本身不做压缩或重写：只追加，历史留到用户删会话为止。

### 每次 `say()` 开始时

下面的步骤由 `AgentSession` 在每次 `say()` 调用模型之前做（`tree()` 结尾也走这里），
调用方不用手动调。

例子：模型要求调用 `read(a)` 和 `read(b)`，`a` 的结果写进去了，进程在写 `b` 之前退出。
文件末尾是 `a` 的结果；下一次 `say()` 从叶子往回跳过它，看到 assistant 只缺 `b`，就补一条
`b` 的失败结果，再发用户的新消息。`open` 只显示历史，什么也不补；用户不继续说话，文件就
一直保持原样。

15. 补工具结果（决策 #23 说的"下一次 say 修复"）：只在叶子的尾部是一轮工具调用时才做。
    从叶子往回连续跳过 role 是 `toolResult` 的 `message` entry，看紧挨着的那条 `message`；
    如果它是 `stop_reason == "tool_use"`、且 `tool_calls` 里的某个 id 没有对应的
    `toolResult`，就给每个缺的调用补一条 `is_error=true` 的结果。结果文本用英文，和工具
    自己的输出一致：
    "The tool call was interrupted before its result was recorded. It may have run;
    check the workspace before repeating it." `details` 留空。补出来的也是一条普通
    `message` entry，和真实结果一样落盘；只补这一次。
    尾部是别的 entry（`model_change`、`thinking_level_change`、`session_info`、
    `context_edit` 等）就不补；`aborted` / `error` / `length` 的 assistant 也不补。
16. 定模型和思考强度：路径上最后一条 `model_change` 是当前模型，没有就看最后一条
    assistant 的 `model`，再没有就用 `stream_fn.model`。路径上最后一条
    `thinking_level_change` 是当前强度，没有就不传；`None` 表示不覆盖
    `LLMConfig.extra` 里的全局设置。模型和强度只由 `set_model` / `set_thinking_level`
    写 entry 选择，智能体 YAML 不能固定它们；选择记在会话里，之后不传也仍然生效。
17. system prompt 不写文件：每次请求前由 `transform_context` 现算，放在消息最前面。
18. 然后进循环。user 消息由它自己的 `message_end` 写入，不在循环前单独写。

### 并发

19. `SessionRegistry.create(*, agent, cwd)` 在 `cwd` 对应的目录里新建会话，用 `IdSource`
    生成 id；`open(*, cwd, session_id)` 先按 `(cwd, session_id)` 看内存里有没有对象，没有
    再让 store 只扫这个目录。同一个对象只建一次；找不到抛 `UnknownSession`。
20. 每个会话两把锁，顺序固定为 run 锁 → 文件锁，不要反过来：
    - run 锁（`asyncio.Lock`）：`say` / `tree` / `compact` 全程持有，拿不到抛
      `SessionBusy`，错误里带上这场 run 的开始时间。
    - 文件锁（`asyncio.Lock`）：包住一次完整的 append（读叶子 + 写 + 落叶子），也包住
      `set_leaf`。叶子只在锁里读写。
21. run 锁没有 TTL：模型客户端自带请求超时，卡住时调用方调 `abort()`；两把锁都在
    `finally` 里释放。
22. `set_model` / `set_thinking_level` / `rename` 不拿 run 锁，只拿文件锁。另一次
    `say` 正在跑时追加的 `model_change` / `thinking_level_change` 会在这条 run 的下一次
    请求生效：`get_request_options` 每次都从路径重算两者，没有“run 开始的快照”。
23. `steer` / `follow_up` 不拿 run 锁。队列是会话对象上的内存 `deque`，每条消息带当前 run
    的 token；`take_*` 只取当前 token 的消息。run 结束时把没取走的标成
    `unanswered / run_ended` 并清空；没有 run 时调用 `steer` 抛 `NotRunning`。
24. `input_state()` 只在本进程有效；进程重启后旧的 id 查不到，抛 `UnknownInput`。README 和
    测试要按这个语义改。
25. 同一个会话文件被第二个进程打开时，文件锁让它失败；不提供"只读打开"。桌面端再次启动
    就报错并提示关掉另一个实例。
26. 写失败算基础设施失败：异常抛给 `say()` 的调用方，不重试；文件保持最后一条完整 entry，
    下一次打开还能读到。

### 上下文

27. `project_entries`：找路径上最新的一条 `compaction`，按 `first_kept_entry_id` 折叠；
    再应用 `context_edit`（v1 只处理 `replacement: null`，把目标 entry 去掉）。顺序保持
    文件里的顺序。
28. `project`：entry 转成消息。`message` 原样；`compaction` / `branch_summary` 合成
    `CompactionSummaryMessage` / `BranchSummaryMessage`；`model_change`、
    `thinking_level_change`、`session_info`、`context_edit` 不产生消息。
29. `context_messages`：每次请求前，`prepare_request` 在 `project` 之后去掉 system
    消息、`aborted` 的回答、缺结果的工具轮，再把相邻的 user 消息合并成一条。
30. `transform_context`：把当前 system prompt 放最前面，再跑一遍第 29 条的过滤。
31. 工具轮配对不变量：每个调用恰好一条结果。加载和投影时丢掉没有对应调用的孤儿结果；
    重复的 `tool_call_id` 只保留第一条。
32. `ToolContext.cwd` 用 header 里的 `cwd`，不用进程的启动目录。相对路径落到会话所在的
    目录；目录被删了就让工具自己报错，会话仍然能打开看历史。

## 7. 目标结构

```text
app/store/
  session.py          header / Entry 联合 / SessionRecord / SessionStore 协议
  session_file.py     新增：FileSessionStore（加载、追加、叶子、锁、目录、查找）
  projection.py       compaction 窗口、context_edit、entry → message
  __init__.py

app/agent/
  session.py          一个会话一个对象：run 生命周期、钩子、收尾
  registry.py         新增：SessionRegistry，一个会话一个对象 + run 锁
  transcript.py       新增：订阅 AgentEvent 写 message entry，处理 context_edit
  queue.py            改成内存 deque + run token
  context.py          加"合并连续 user 消息"
  compaction/         跟着 Entry 形状改
  skills.py           不变
  config.py           不加模型或 thinking_level

app/bootstrap.py      打开 sessions 目录，不连数据库
app/settings.py       去掉 DATABASE_URL，加 SESSIONS_DIR（默认 ~/.reuben-agent/sessions）
```

`StreamOptions` 加 `thinking_level`，`ThinkingLevel` 定义在 `core/llm.py`，取值和 pi 一致
（`off` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`）。`app/llm/litellm.py`
负责把它翻成 provider 参数：`off` 不传，其余先按 `reasoning_effort` 传；某个 provider
需要别的形状时改 `app/llm/`，不把 provider 名字写进会话层。`AgentConfig` 不加模型或
`thinking_level`：它们只由会话 entry 决定。

`SessionStore` 的最终形状（不再有租约、`epoch`、`move_to`、`set_model`）：

`append` / `path` / `leaf` / `set_leaf` / `get_entry` 只操作已经 `create` 或 `find` 过的
会话；store 记着它的文件路径，不再按目录查。

```text
create(*, agent, cwd) -> SessionRecord               # 生成 id；只在内存里立记录，第一个 entry 才建文件
find(*, cwd, session_id) -> SessionRecord | None     # 只扫这个 cwd 的目录，按 header.id 取第一份
append(session_id, entries) -> list[Entry]           # parent_id 和 timestamp 由 store 在锁里填
path(session_id, *, up_to=None) -> list[Entry]
leaf(session_id) -> str | None
set_leaf(session_id, entry_id) -> None               # 只改内存；tree 用
get_entry(session_id, entry_id) -> Entry
list(*, cwd, limit=50) -> list[SessionRecord]        # 只列这个 cwd 的会话；name 取最新 session_info，按 mtime 倒序
delete(*, cwd, session_id) -> None                   # 关掉句柄再删文件；另一个打开者持有时拒绝
close() -> None                                      # 释放所有文件句柄和 flock
```

`SessionRecord` 只有 `id`、`agent`、`cwd`、`name`、`created_at`、`updated_at`。没有
`current_entry_id`（叶子在 store 里），没有 `model`（从路径推导）。

删掉：

```text
app/store/db.py
app/store/bus.py
app/store/sink.py
app/store/events.py
app/store/events_postgres.py
app/store/lease.py
app/store/lease_postgres.py
app/store/input.py
app/store/input_postgres.py
app/store/session_postgres.py
app/store/migrations/
app/agent/audit.py
app/agent/reaper.py
psycopg 依赖
```

`AgentSession` 对外的方法：

```text
id: str                                        # create 时生成，写进 header
say(text, *, skill=None) -> RunResult
tree(*, from_entry_id, text, skill=None, summarize=False,
     summary_instructions=None) -> TreeResult
compact(*, instructions=None) -> CompactionResult
steer(text) -> str
follow_up(text) -> str
input_state(input_id) -> QueuedInput
set_model(model) -> None
set_thinking_level(level) -> None
rename(name) -> None
subscribe(listener) -> Callable[[], None]     # 转发 AgentEvent 给界面
close() -> None
```

没有 `EventBus`：`subscribe` 把每个 run 的 `AgentEvent` 直接转给调用方；`RunResult.run_id`
只用来关联日志。

`say()` 不是只发一句话：它先按 §6 修补文件尾部的半轮工具调用，再定模型，然后才进模型
循环。修复是会话层的职责，调用方不用调额外方法。

## 8. 三个阶段

每个阶段单独提交，结束时 `uv run pytest -q` 和 `uv run ruff check` 必须干净。
不允许跨阶段混改。

### 阶段 1：entry 形状、投影和文件存储

这一阶段只改存储的形状，`bootstrap` 仍然接 PostgreSQL，程序行为不变。

- [x] `store/session.py`：`Entry` 改成带标签的联合（`type` 决定分支），公共字段是
      `id` / `parent_id` / `timestamp`；`message` entry 才带 `message` 字段。
      加 `SessionHeader`、新的 `SessionRecord`；`SessionRecord` 暂时保留 `model` /
      `current_entry_id`，因为 PostgreSQL 实现还在用，阶段 2 再删。
- [x] `store/projection.py`：`project_entries` 处理 compaction 和 `context_edit`；
      `project` 负责 entry → message。
- [x] `agent/compaction/{prepare,resources,serialize,branch}.py`：按 entry 的 payload 读，
      跳过非 `message` entry 再算 token 和切点。
- [x] `agent/session.py`：构造 compaction / branch_summary entry 的地方跟着改；
      这一阶段不碰会话流程。
- [x] `store/session_postgres.py`：读写时在旧 `kind`（`compactionSummary` /
      `branchSummary`）和新 entry 类型之间映射。阶段 1 不写新类型，所以不加迁移。
- [x] `tests/fakes.py::InMemorySessionStore`：按新的 `Entry` 存。
- [x] `store/session_file.py`：加载、首次写、追加、叶子、`flock`、目录布局、`find` /
      `list` / `delete`、写失败截断。
- [x] 新增 `tests/test_session_file.py`。

验收：

- [x] 既有行为测试通过。断言可以随 `Entry` 的构造方式调整，但被验证的行为不变。
- [x] 新测试覆盖：目录布局（含长路径回退）、header 校验、`version > 3` 拒绝、首次写建文件、
      追加后重新加载、尾部半行、中间坏行、缺 `parent_id`、重复 id、叶子、compaction 投影、
      `context_edit` 投影、`find` / `list` / `delete`、`find` 只扫给定 `cwd` 的目录
      （别的目录里的同 id 文件找不到）、写失败后文件仍以 `\n` 结尾且下一条可读、
      `flock` 挡住第二个打开者、所有 entry 类型的 round-trip
      （含 `model_change` / `thinking_level_change` / `session_info` / `context_edit`）。
- [x] 文件存储在阶段 1 没有被 `bootstrap` 使用。
- [x] 没有新增迁移。

### 阶段 2：会话层切到文件

这一阶段把 `AgentSession` 从 PostgreSQL 换到文件，旧代码暂时留着但不再被调用。

- [x] `agent/registry.py`：`create(*, agent, cwd)` / `open(*, cwd, session_id)`、按
      `(cwd, session_id)` 复用对象、`close`；测试里注入固定的 `IdSource`。
- [x] `agent/transcript.py`：订阅 `message_end` 写 message entry、分配 entry id；
      提供 `hide(entry_id)` 写 `context_edit`，以及 `last_assistant_entry_id`。
- [x] `agent/session.py`：去掉 `_leased` / `_keep` / `epoch` / auditor / `InputStore`；
      一个对象绑定一个会话，方法不再带 `session_id`；接入 registry、transcript、内存队列。
- [x] `agent/session.py`：每次 `say()` 开始时按 §6 的顺序补工具结果、定模型和思考强度；
      `ToolContext.cwd` 用 header 的 `cwd`；`prepare_request` 从路径重算模型和强度。
- [x] `agent/session.py`：`fork` 改名 `tree`，`ForkResult` 改名 `TreeResult`，
      `CannotFork` 改名 `NotABranchPoint`，测试文件改名 `tests/test_tree.py`。
- [x] `agent/session.py`：`set_model`、`set_thinking_level`、`rename`、`subscribe`。
- [x] `core/llm.py`：`ThinkingLevel` 和 `StreamOptions.thinking_level`；
      `llm/litellm.py`：把级别翻成 `reasoning_effort`（`off` 不传）；
      `agent/config.py`：不加模型或 `thinking_level`。
- [x] `agent/queue.py`：内存 `deque` + run token；空闲时 `NotRunning`，run 结束清队列。
- [x] `agent/context.py`：合并相邻 user 消息。
- [x] `store/session.py`：协议瘦身到 §7 的形状；删 `move_to`、`set_model`、`messages`、
      `all_entries`、租约参数，以及 `SessionRecord` 上的 `model` / `current_entry_id`；
      `find` / `list` / `delete` 都带 `cwd`，不再全局查找。
- [x] `bootstrap.py`：组装 `FileSessionStore` + `SessionRegistry`；`Runtime` 只留
      `store` / `registry`；`close()` 关 registry。
- [x] `settings.py`：加 `SESSIONS_DIR`，去 `DATABASE_URL` 和 `require_database_url`。
- [x] 测试：假 store 换成 `tmp_path` 下的真文件；`tests/test_audit.py` 改成
      `tests/test_transcript.py`。

验收：

- [x] 一轮带工具的对话能跑完，本次新写入的 `message` entry 和 `RunResult.messages`
      的尾部一致。
- [x] 跑完一轮后，`session.id` 和 header、文件名一致；关掉进程后用
      `registry.open(cwd, session.id)` 能拿回同一个会话。
- [x] 从另一个工作区 `open` 同一个 id 抛 `UnknownSession`（会话只属于它的 cwd 目录）。
- [x] 结束进程后重新打开，能接着上一轮继续。
- [x] 上下文溢出触发压缩重试后，文件里有 `context_edit`，下一次请求不带失败的回答。
- [x] 手工把文件尾部截掉一半，能打开；下一次 `say()` 补上缺失的工具结果，结果文本说明
      工具可能已经执行。
- [x] 同一个会话并发调用 `say`，第二个抛 `SessionBusy`；第一场结束后第二个能正常跑。
- [x] `set_model` 写一条 `model_change`，这场 run 的下一次请求用新模型（用假 LLM 记录
      收到的模型名）。
- [x] `set_thinking_level("high")` 写一条 `thinking_level_change`，下一次请求带着
      `thinking_level="high"`；`off` 时不发推理参数；YAML 里的 `thinking_level` 能作为
      会话初值（后来改为不允许 YAML 固定强度）。
- [x] `steer()` 在 run 进行中能送达；空闲时抛 `NotRunning`；run 结束后没取走的消息查得到
      `unanswered / run_ended`。
- [x] 从别的目录打开会话，读工具解析相对路径时用的是 header 的 `cwd`。
- [x] 第二个进程打开同一个文件抛 `SessionLocked`。
- [x] `rename` 后 `list()` 返回新名字。
- [x] 写失败时 `say()` 抛异常，文件最后一行完整，重新打开能读到写失败之前的内容。

### 阶段 3：删掉 PostgreSQL 和旧文档

- [x] 删掉 §7 列出的文件和目录。
- [x] `pyproject.toml` 去掉 `psycopg`。
- [x] `settings.py` 去掉 `require_database_url`。
- [x] 删掉 `tests/pg.py`，以及只测数据库的 `tests/test_db.py`、`test_migrations.py`、
      `test_event_store.py`、`test_lease.py`、`test_input_queue.py`、`test_reaper.py`、
      `test_postgres_run.py`。
- [x] `tests/test_events.py`、`tests/test_event_sink.py` 随 `RunEvent` 一起删。
- [x] 重写 `tests/test_bootstrap.py`（不接数据库也能组装）；把
      `tests/test_session_store.py` 改成对 `FileSessionStore` 的契约测试；
      `tests/test_queue.py`、`tests/test_session_queue.py` 按内存队列改写。
- [x] `.env.example` 去掉 `DATABASE_URL`，加 `SESSIONS_DIR`。
- [x] `README.md`：配置表、启动步骤（`registry.create` 建会话、`session.say` 对话）、
      `input_state` 的语义、去掉数据库和迁移说明；`app/resources/agents/example.yaml` 的用法注释同步。
- [x] Docker：`SESSIONS_DIR` 指到挂载点，或删掉 Docker 跑法；两种都要在 README 写清。
- [x] 重写 `docs/architecture.md` 的存储、租约、队列、事件章节。
- [x] `docs/architecture.md`、`README.md` 里的"fork"改成"tree"。
- [x] 更新 `docs/plan.md` 里作废的条目（见 §10）。
- [x] 更新 `AGENTS.md`：目录规则、store 只碰会话文件、删掉 psycopg / `tests/pg.py` 相关规则。

验收：

- [x] `grep -R -E --include='*.py' --exclude-dir=__pycache__ "psycopg|DATABASE_URL|run_event|session_lease|InputStore|EventBus" app tests`
      没有结果。
- [x] `uv run pytest -q && uv run ruff check` 干净。
- [x] 清空 `~/.reuben-agent/`，从头启动能跑完一轮对话，再启动一次能接着聊。
- [x] 文档里的文件和函数名都能在仓库里找到。

## 9. 和 pi 的差异

这些是有意不一致的地方，不是遗漏：

| 差异 | 原因 |
| --- | --- |
| 每次 append 后 fsync；写失败截断到原 offset | 桌面端断电概率低，但一次 fsync 是毫秒级，值得付；只回滚内存会把下一条并进半行 |
| 单进程多窗口 + run 锁 + 文件 `flock` | pi 是单进程单会话的 CLI，不需要 |
| 合并连续 user 消息 | 直连 LiteLLM + Anthropic，不合并会 400 |
| 崩溃后下一次 `say()` 开始时补工具结果；abort 不补 | pi 不补；我们补崩溃是因为工具可能已经改了文件 |
| 同文件换分支叫 `tree`，不提供 `/fork`、`/clone`（新文件复制分支） | 名字和 pi 对齐；拆成独立会话的需求还没出现 |
| 没有 `usage`、`label`、`custom`、`custom_message` | 界面还没用到；加之前先有消费者 |
| 思考强度存 `level`，先统一翻成 `reasoning_effort` | pi 有按 provider 的 sampling 表；我们先让 litellm 处理，需要时再在 `app/llm/` 加映射 |
| `context_edit` 只支持 `replacement: null` | 消息编辑还没做，先把隐藏机制跑通 |
| 目录名超长时加 hash 后缀 | pi 的纯路径编码可能超过文件系统 255 字节上限 |
| 字段用 snake_case | Python 侧直接序列化；语义不变 |
| 坏行记 warning | pi 静默跳过；桌面端要能发现"前提被破坏" |
| header 必须有 `version` | pi 把缺失当 1；我们只写 `version: 3`，读取接受 1、2、3，缺了说明文件被改坏了 |
| 不做已有 PostgreSQL 会话的迁移 | 还没有真实用户数据；导出脚本的成本不值得 |

## 10. 作废的旧约定

`docs/plan.md` 顶部的说明已经把存储相关章节标成由本文件取代。正文里下面这些条目在阶段 3
一并标掉（保留历史，不删行）：

- §2 "多实例互斥：会话租约表 + fencing epoch"
- §2 "崩溃恢复：reaper 扫 running 但租约过期的 run"
- §2 "工具幂等：unique (session_id, tool_call_id)"
- §5.1 的 fork 语义，以及 P5 里依赖 `move_to` 的实现（文件格式下叶子只在内存，`tree` 改
  内存叶子，靠之后追加的 entry 落盘）
- §5.1 里的 `AgentSession.fork` / `ForkResult` 命名，改成 `tree` / `TreeResult`
- §6.2 "事件分两层"（`RunEvent` 整套删掉）
- §6.3 不变量 10、11、12（事件序列快照、租约、跨进程插话）
- §7 能力矩阵里的"多实例互斥""审计事件"两行
- P4 / P5 里打勾的租约、`InputStore`、reaper、`Auditor`、`RunEvent` 相关条目
