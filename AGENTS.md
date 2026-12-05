# AGENTS.md

给改这个仓库的人（包括 AI）的规则。先读 `README.md`，再读要改的那个文件本身。

## 命令

```bash
uv run pytest -q                # 全部测试
uv run ruff check               # 代码检查
uv run ruff format --check      # 格式检查
```

提交前这两条必须干净：

```bash
uv run pytest -q && uv run ruff check
```

`ruff format --check` 也会检查 Markdown 里的 Python 代码块，所以改完 `README.md` 也要跑一次。

会话测试在 `tmp_path` 下建真文件，不连数据库，也不需要 mock 文件系统。

## 结构规则

依赖只能单向，外层可以依赖内层，反过来不行：

```
settings.py    只有部署参数，不读环境变量，不 import 其它 app 模块
core/          只依赖 core/ 自己
llm/           依赖 core/
store/         依赖 core/
agent/         依赖 core/、llm/、store/
resources/     随版本发布的智能体 YAML 和技能，只由 bootstrap 定位
ui/            依赖 core/、agent/、store/、bootstrap；只读快照，不碰会话文件
bootstrap.py   依赖全部，是唯一的组装点
```

三条硬规则，由 `tests/test_layers.py` 扫描源码强制：

1. `app/core` 不能 import `app.agent`、`app.store`、`app.llm`。
2. `app/store` 不能 import `app.agent`。
3. `app/agent` 不能 import `app.llm.litellm`，只能依赖 `app/core/llm.py` 里的
   `StreamFn` 协议。

另外：

- 只有 `app/store` 能碰会话文件、`flock`、`fsync`。其它包通过 `SessionStore`
  协议访问历史；`app/store/session_file.py` 是唯一实现。
- 只有 `app/llm/key_store.py` 能碰 `~/.silico/provider-keys.json`。界面通过
  `Runtime.set_provider_key()` 保存，不自己读文件，也不把明文 Key 放进快照或日志。
- `app/ui` 只通过 `UiService` 的 JSON 快照和事件队列读会话，不自己拼 entry，也不在
  前端做第二套会话逻辑；`app/ui/bridge.py` 只做线程/参数/信封的转换。
- `app/core` 不碰会话文件。`Agent` 必须能用假 `stream_fn` 和假订阅者单独跑完一场 run。
- 一个概念一个文件，文件按概念命名，不按大小拆。同一个文件里出现第二个概念就拆出去。
- 会话文件格式版本是 3（读取仍接受 1、2）；要改格式就加新版本，并按 `version` 拒绝或升级，
  不改写已有行。

## 代码规则

- 每个导出的函数、类、方法有一行 docstring，说明它做什么或保证什么。不复述函数名。
- 不用布尔开关参数改变行为。要两种行为就写两个函数，或者用带标签的联合类型表达意图。
- 状态和结果用带标签的联合类型：`type`、`role`、`stop_reason`、`kind` 这类字段决定分支。
  `isinstance` 只用于判断消息和事件的联合类型，不要用可选字段去猜现在是什么状态。
- 短函数，单一职责。大约 40 行就要有理由；一个 `match` 覆盖联合类型的所有分支不算长。
- 不复制粘贴同样几行。只被调用一次的 helper 直接内联。
- 不预留位置：只有一个字段的包装、只有一个实现的协议、只有一个调用方的抽象，都不加。
- 注释只写不显然的“为什么”（成本、竞态、已经定下的规则），不写下一行做了什么。
- 运行逻辑里的时间和 id 从注入的 `Clock` / `IdSource` 取，这样测试能控制。
  消息结构自身用的默认时间戳是例外。
- 错误分三层处理：
  - 工具自己失败：抛 `ToolFailure(content, details=...)`，模型会看到 `content`，运行继续。
    参数不合法抛 `ValueError`，会被翻译成“拒绝了输入”。
  - 模型失败：编码在 `AssistantMessage.stop_reason`（`error` / `length` / `aborted`）里，
    不抛异常。
  - 基础设施失败（文件写不进去、另一个进程占了文件）：往上抛，由调用方收尾；
    写失败时 store 会截断回原 offset，不留半行。
- 给模型看的文本要准确：`ToolFailure` 的 `content` 和 `details` 必须说同一件事。

## 测试规则

- 一个源文件至少对应一个测试文件（行为多时可以拆成多个），测试名要能读成一句话：
  读的人从名字就该知道什么行为坏了。
- 新增行为先加测试。修 bug 先写能复现的测试。
- 测试是行为的记录，不是设计的理由。删一段代码前先跑测试：挂了说明有行为依赖它；
  都过就说明没人用它，别拿“将来可能用到”当保留的理由。
- 时间用 `tests/fakes.py::FixedClock`，id 用 `SequenceIds`，模型用 `FakeLLM` /
  `StreamingFakeLLM`，存储用 `tests/fakes.py::file_store` 在 `tmp_path` 下建真文件。
- 测试里不要靠 `sleep` 等后台任务，用事件或显式的同步点。
- 公共断言放 `tests/checks.py` 或 `tests/helpers.py`，不要在多个测试里重复写同一段遍历。

## 新增一个工具

1. 在 `app/core/tools/` 下建文件，定义 `Args(BaseModel)` 和用 `@tool` 装饰的 handler。
   handler 可以是同步函数（会在线程里跑）或 `async` 函数。
2. 声明 `resources(args) -> (读过, 改过)`。这是压缩摘要里文件清单的唯一来源，
   `agent/compaction` 不按工具名猜。`bash` 这种无法从参数推断的工具就留空。
3. 输出可能很长时，在 handler 里自己用 `truncate_head` / `truncate_tail` 截断，
   并在文本里说明保留了哪些行。外面没有第二道统一截断。输出是流、事后再也读不到
   的时候（`bash`），用 `app/core/output_capture.py` 的 `OutputCapture`：
   它只留尾部，超过限制就把全文写进临时文件，notice 里带路径。
4. 在 `app/bootstrap.py` 的默认工具里注册它。
5. 在 `tests/` 加测试，覆盖成功、参数错误、执行失败三种情况。

## 新增一个工作流

1. 在组合层把业务步骤写成 `Node(name, description, handler)`；handler 可以是同步函数或
   `async` 函数，收到只读的输入映射和本次调用的 `ToolContext`，返回要合并的输出映射或
   `None`。
2. 用 `Workflow(name, description, nodes)` 按执行顺序组装。节点之间只有顺序和数据传递，
   需要条件分支就在节点内部判断，或者拆成多次工具调用。每个 step 记录该节点收到的
   `inputs` 和返回的 `outputs`，模型不用自己还原。
3. 用 `workflow_tool(workflow)` 包成普通 `Tool`，再通过 `build_runtime(tools=...)` 注册。
   不要给 Workflow 另造一套执行引擎，也不要让 Agent 直接调用内部节点。
4. 节点需要模型或底层工具时，在组合层用闭包注入；调用工具时把 handler 收到的
   `ToolContext` 传进去。节点内部怎么实现不归 Runtime 管。
5. 在 `tests/` 覆盖：全流程跑完、节点失败停在哪里、失败前已完成的部分怎么报出来。
6. 节点返回大结果时不用自己截断；`workflow_tool` 会保留尾部，并把完整 JSON 写进临时
   文件，notice 里带路径。
7. 节点的 `print()` / `logging` 是给人看的，只到进程输出，不进模型上下文；模型需要的
   结果放进返回的结构化字段，不要塞日志。节点失败时 Runtime 记录带堆栈的错误日志。

## 新增一个钩子

钩子是“内核遇到不知道怎么处理的事，回头问组合层”的接口。字面位置在
`app/core/agent_loop.py::AgentLoopConfig`，调用点也在那个文件；
`app/core/agent.py::AgentOptions` 继承它，只多一个 `tools`，不用再抄一遍字段。

1. 在 `AgentLoopConfig` 加字段，docstring 写明什么时候被调用。
2. 在 `agent_loop.py` 对应位置调用。钩子只能观察或替换上下文，不能改事件顺序。
3. 会改变流程的钩子返回带标签的联合类型（参考 `TurnDecision`、`ToolCallDecision`、
   `TurnUpdate`），不要返回布尔值。替换上下文的钩子返回新的 `list[Message]`。
4. 在 `tests/test_agent_loop.py` 锁住调用时机：用会记录顺序的假钩子，断言它和
   `tool_execution_start`、`turn_end` 等事件的相对位置。

**调用顺序的权威是测试**：`tests/test_agent_loop.py::test_the_hooks_run_in_the_documented_order`
里那个断言就是钩子顺序的全部约定，改了顺序就改它，别在这里另写一份。

已有的钩子：`get_request_options`、`convert_to_llm`、`transform_context`、
`prepare_request`、`prepare_next_turn`、`finish_turn`、`get_steering_messages`、
`get_follow_up_messages`、`before_tool_call`、`after_tool_call`。

`prepare_next_turn` 没有被 `AgentSession` 接上：压缩的活由 `prepare_request` 承担，它每次
请求前都跑一遍。内核里留着它，等它有一件 `prepare_request` 做不到的事（往对话里追加消息）
再接线。

`finish_turn` 返回 `continue` 的字面含义是“用给定上下文把这一轮再发一次”；内核不认识
“为什么重发”，判断溢出还是截断归组合层。当前 `AgentSession` 只在上下文溢出和输出被截断
后返回它。工具轮、steering、follow-up 不需要它，它们本来就是循环继续的理由。

## 不要做的事

- 不要在 `app/core` 里 `import app.store`、`app.agent`、`app.llm`。
- 不要在 `app/agent` 里 `import app.llm.litellm`。要模型就收一个 `StreamFn`。
- 不要在 `app/store/session_file.py` 之外碰会话文件、`flock` 或 `fsync`。
- 不要在 `app/store` 之外拼 `Entry` 的 JSON 行，也不要在加载后改写已有行。
- 不要加环境变量入口：凭证只来自用户在设置里保存的 `provider-keys.json`，部署配置只来自
  仓库根目录的 `providers.yaml` / `models.yaml`。`providers.yaml` 只声明 `requires_key`
  和端点，查不到就报错，不回退到别的 Provider 或别的目录。
- 不要在仓库根目录之外找 `providers.yaml` / `models.yaml`：默认路径按 `app/` 的位置算，
  不按当前工作目录，也不按环境变量。
- 不要在 `app/llm/key_store.py` 之外读写 `provider-keys.json`，也不要把明文 Key 返回给
  页面、写进会话文件或日志；页面只能拿到 `mask_key()` 的掩码。
- 不要让工具名出现在压缩逻辑里（例如 `if call.name == "read"`）。用 `Tool.resources`。
- 不要在工具外面再做一层统一截断，也不要让工具返回没有说明的截断文本。
- 不要把工作流节点分成 LLM Node、Code Node、Tool Node 再设计三套接口；节点只是业务步骤。
- 不要给工作流加 YAML 定义、可视化编辑器或独立于 Agent Loop 的服务，除非业务真的需要。
- 不要在 `app/ui` 里直接读写会话文件，也不要在页面里重新实现压缩或分叉规则；它们来自
  `UiService` 快照和 AgentSession。
- 不要给桌面页面加构建步骤或 CDN 依赖：`app/ui/assets/` 里的文件就是发布内容。
- 页面 CSP 的 `script-src` 必须保留 `'unsafe-eval'`：pywebview 用 `new Function`
  注入 JS API，去掉它桥接会整个消失。仍然不允许 inline script、远程脚本或 CDN。
- 不要加并行工具调用：工具一次只跑一个，也不加“是否并行”这种开关参数。
- 不要用“这个会话正在跑”的内存标志代替 run 锁；跨进程由文件锁挡住，不留快速路径。
- 不要在队列里放不属于当前 run token 的消息：上一场 run 没读走的消息不能喂给下一场。
- 不要给智能体或技能加用户可写目录或环境变量入口：它们是发布内容，改内容等于发新版。
- 不要让 `app/agent` 自己猜资源路径；内置智能体和技能由 `bootstrap` 从 `app/resources/` 传入。
- 不要把 `AgentEvent` 或运行过程写进会话文件：文件里只有 entry，界面上看到的和文件里的一致。
- 不要删掉或弱化现有测试，除非同时说明行为为什么变了。

## 提交

- 一个改动一个提交，提交信息说明“为什么”，不只说“改了什么”。
- 提交前跑 `uv run pytest -q` 和 `uv run ruff check`；失败就不要提交。
- 文档（`README.md`、`AGENTS.md`）用中文；代码注释与该文件已有风格保持一致。
