# reuben-agent

一个用 Python 写的小型对话代理（agent）运行环境。

它负责跑完这样一件事：用户说一句话 → 模型回答 → 模型要求调用工具 → 程序执行工具 →
把结果交回模型 → 模型继续回答，直到模型不再要求调用工具。对话写进本地会话文件，
一个会话一个文件，可以随时回看、接着聊、切回旧位置。

内核（`app/core`）不认识会话文件，也不认识模型 SDK，可以用假模型单独跑完一场对话；
存储、模型访问、会话管理分别放在另外三层。启动程序不需要任何外部服务。

## 能力

| 能力 | 说明 |
| --- | --- |
| 多轮工具调用 | 内置 `read`、`write`、`edit`、`bash` 四个工具，模型按需调用 |
| 图片输入 | `say` / `steer` / `follow_up` 可以带图片；`read` 读到图片时把它作为附件交给模型 |
| 会话记录 | 一个会话一个只追加的 `.jsonl` 文件；条目构成一棵树，可以在旧位置重开分支 |
| 单写者 | 同一个会话同一时间只允许一场 run；进程内用 run 锁，跨进程用文件锁 |
| 插话 | `steer` / `follow_up` 让运行中的对话看到新消息；只在本进程有效 |
| 自动压缩 | 上下文接近模型上限时，先把旧对话摘要成一段，再继续 |
| 失败重试 | 模型输出被截断或上下文超长时，压缩后只重试一次 |
| 分支摘要 | 切回旧位置时，可以选择把离开的那段对话摘要成一段 |
| 崩溃修复 | 下一次 `say()` 开始时补上缺失的工具结果，避免模型重做已经跑过的工具 |
| 内置智能体 | 每个 YAML 是一个智能体，随版本发布；会话记住自己的智能体，重开时自动找回 |
| 内置技能 | Markdown 技能说明随版本发布，注入提示词；模型也可以自己读取技能文件 |

## 不做什么

- 不提供命令行界面、HTTP 服务或终端界面。目前它是一组可导入的库。
- 不做并行工具调用。工具一次只跑一个。
- 不接 MCP、插件、扩展。
- 不支持用户自己添加或修改智能体、技能：这两样是发布内容，改它们等于发新版。
- 不做 YAML 工作流、流程图、节点编排。
- 不保存运行事件。`AgentEvent` 只在进程内分发给界面，没有第二套持久事件。
- 不跨进程协调。同一个会话文件被第二个进程打开时会直接失败。

## 环境要求

- Python 3.13 或更高版本
- [uv](https://docs.astral.sh/uv/)（用来装依赖；也可以直接用 pip）

没有数据库、迁移或后台服务要准备。

## 快速开始

1. 安装依赖：

   ```bash
   uv sync
   ```

2. 复制配置并填写：

   ```bash
   cp .env.example .env
   ```

   `.env` 里至少要填 `MODEL`，以及 `MODEL` 所属 provider 的密钥
   （默认那行是 `DEEPSEEK_API_KEY`）。`MODEL` 是 litellm 的模型名，斜杠前面那段
   决定用 `providers.yaml` 里的哪个 provider：`deepseek/deepseek-chat` 读
   `DEEPSEEK_API_KEY`、走 `https://api.deepseek.com/v1`。换模型时密钥跟着换，
   不需要改别的。`MODEL` 必须已经登记在 `models.yaml` 里，否则启动就报错。

3. 写一个脚本跑一场对话（存成 `demo.py`）：

   ```python
   import asyncio
   import os

   from app.bootstrap import build_runtime


   async def main() -> None:
       runtime = await build_runtime()
       try:
           # 用户从 runtime.agents.list() 里选一个 id，再选一个工作目录。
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

   会话文件会出现在 `~/.reuben-agent/sessions/<编码后的工作目录>/` 里；
   设置 `SESSIONS_DIR` 可以换位置。

4. 下次启动接着聊：

   ```python
   runtime = await build_runtime()
   session = await runtime.registry.open(cwd=os.getcwd(), session_id="上一次打印的 id")
   await session.say("继续")
   ```

`registry.create(agent_id, cwd)` 只接受清单里存在的 id，只生成 id 和 header，
第一条消息写进去时才建文件。`registry.open(cwd, session_id)` 只在 `cwd` 对应的
目录里找，不会跨工作区搜索；找不到抛 `UnknownSession`。打开时会按会话文件里的
agent id 找回配置，不需要调用方再传一次。

## 配置

`Settings`（`app/settings.py`）从环境变量读取配置：

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `MODEL` | 是 | 默认模型名，交给 litellm；必须登记在 `models.yaml` 里 |
| `MODELS_FILE` | 否 | 模型目录的位置，默认 `models.yaml` |
| `PROVIDERS_FILE` | 否 | provider 表的位置，默认 `providers.yaml` |
| `SESSIONS_DIR` | 否 | 会话目录，默认 `~/.reuben-agent/sessions` |
| `DEEPSEEK_API_KEY` 等 | 视服务而定 | `providers.yaml` 里 `api_key_env` 点名的变量，一个 provider 一个 |

### 模型目录

`models.yaml` 是这个程序允许使用的全部模型，也是“模型能不能看图”的唯一来源。
请求一个没登记的模型不会发出去：默认模型在启动时报 `ConfigError`，`set_model()`
在写入 entry 之前报错。每个模型都要声明 `input`，至少要包含 `text`；写了 `image`
的模型可以接收图片。

```yaml
models:
  deepseek/deepseek-chat:
    input: [text]
  deepseek/deepseek-flash:
    input: [text, image]
```

目录里每个模型的 provider 前缀也必须出现在 `providers.yaml` 里，否则启动时报错。
换模型等于改发布配置：在 `models.yaml` 里加一行，或者沿用已有的一行。
图片只由 `models.yaml` 的 `input` 决定怎么发；没有声明 `image` 的模型仍然能读完整
对话，只是图片会在请求前被替换成一句文字占位，历史里的图片不会丢。

### provider 和密钥

仓库里的 `providers.yaml` 是“模型前缀 → 密钥和地址”的表，`LLMClient` 按模型名的前缀
查表：`deepseek/deepseek-chat` 用 `deepseek` 那一条，`openai/gpt-4o-mini` 用 `openai`
那一条。所以模型名前缀变了，密钥和地址也跟着换，不会出现“换了模型、还在用上一个
模型的 key”。

```yaml
providers:
  deepseek:
    api_key_env: DEEPSEEK_API_KEY
    base_url: https://api.deepseek.com/v1
```

- 密钥只写在环境变量里，`api_key_env` 只写变量名；表里直接写 `api_key` 会报错。
- `api_key_env` 留空的 provider 不发密钥，给不用鉴权的本地服务用。
- 模型前缀不在表里、或者表里声明了变量但变量是空的，都直接报错，不会退回到别的
  provider 的 key。这种情况会在启动时（默认模型）或第一次请求时（会话另选的模型）
  抛 `ConfigError`，不会静默发出签名错误的请求。

每个智能体的配置写在 `app/resources/agents/*.yaml` 里（见
`app/resources/agents/example.yaml`），随版本发布。`id` 是永久身份，会话文件记的就是
它；`name` 和 `description` 只给选择界面用，`hidden` 表示从选择列表里下架但旧会话
仍能找回。其余字段包括 `system_prompt`、`tools`、`skills`、`max_steps`、
`temperature`、`max_tokens`、`context_window`、`reserve_tokens`、`keep_recent_tokens`。
写错的键会直接报错，不会被忽略。模型和思考强度不属于智能体配置：由会话用
`set_model` / `set_thinking_level` 选择，记在会话文件里。

改智能体或技能内容等于发新版：启动时从包内读取，不访问网络，也不给用户覆盖目录的入口。
旧会话按文件里的 `id` 找回智能体；如果某个 id 在这一版里没有了，历史仍可读，但继续
发消息会报 `UnknownAgent`。

## 常用操作

下面的片段假设 `runtime` 已经建好，`session` 是 `registry.create` 或 `registry.open`
返回的对象。智能体在创建会话时选定，之后 `say()` / `tree()` / `compact()` 都不再收配置。

**列出可选智能体**：

```python
for agent in runtime.agents.list():
    print(agent.id, agent.name, agent.description)
```

**继续同一场会话**：对同一个 `session` 再调一次 `say()`。程序会从当前分支的末尾接着聊。

**换模型或思考强度**：`set_model()` / `set_thinking_level()` 从下一次请求开始生效，
选择以 entry 的形式写进会话文件，重开也还在。`set_model()` 只接受 `models.yaml`
里登记过的模型。

```python
await session.set_model("openai/gpt-4o-mini")
await session.set_thinking_level("high")
```

**发送图片**：给 `say()` 传 `ImageContent`，图片会先按发布策略整理（只保留 PNG、
JPEG、GIF、WebP，其他格式转 PNG；最长边压到 2000 像素以内；base64 不超过 4.5MB），
再随用户消息一起写进会话文件。图片直接内联在 JSONL 里，没有单独的文件目录。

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

`steer()` 和 `follow_up()` 也接受 `images=`。如果当前模型没有在 `models.yaml` 里
声明 `image`，请求里会换成文字占位，但文件和界面里的图片仍然保留。`read` 工具读到
图片文件时也会走同一条路，把图片作为工具结果的一部分交给模型。

**切回旧位置并开新分支**：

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
    summarize=True,  # 把离开的那段对话摘要后带回来；默认不摘要
)
print(switched.run.output)
print(switched.summary_entry_id, switched.summary_error)
```

两条拒绝规则都在写入之前生效，会话原封不动：

- 只能从说完话的 assistant 消息切；用户消息、带 `tool_calls` 的回答、工具结果都会抛
  `NotABranchPoint`。
- 如果目标就是当前分支的末尾，那就没有“离开的分支”可摘要，`summarize=True` 会抛
  `NothingToSummarize`；这种情形本来就和 `say()` 一样，直接 `say()` 即可。

`tree()` 只改内存里的叶子，不写 entry；`summarize=True` 时在下一次 `say()` 之前追加一条
`branch_summary`。

**手动压缩**（不等上下文超限）：

```python
result = await session.compact()
print(result.tokens_before, "->", result.tokens_after)
```

**在运行中插话**：`steer()` 让正在跑的对话在下一步之后看到你的消息；`follow_up()`
让它在本来要停下来时再多做一轮。队列只在当前进程的内存里，所以不能在另一个进程里
给这场运行插话。

```python
steer_id = await session.steer("顺便看一下 README 里有没有过时的命令")
follow_up_id = await session.follow_up("最后用中文总结一下")

# 那场运行结束之后
state = await session.input_state(follow_up_id)
print(state.status, state.reason)  # done None / unanswered max_steps
```

`status` 依次是 `queued`（还在等）、`placed`（已经放进某一轮）、`done`（答了）、
`unanswered`（没答，`reason` 说为什么）。`input_state()` 只在本进程有效：进程重启后
旧的 id 查不到，抛 `UnknownInput`。没有 run 时调用 `steer()` / `follow_up()` 抛
`NotRunning`。

**订阅运行事件**：`subscribe()` 把 `AgentEvent` 直接转给界面；事件不落盘。

```python
unsubscribe = session.subscribe(lambda event: print(event.type))
try:
    await session.say("继续")
finally:
    unsubscribe()
```

**读出记录**：`runtime.store` 是只读视图（`SessionReader`），能查条目和会话列表，
改不了任何东西。写只经过 `session` 或 `registry`，它们持有 run 锁。

```python
entries = await runtime.store.path(session.id)  # 当前分支的条目，按顺序
sessions = await runtime.store.list(cwd=os.getcwd())  # 这个工作区的会话
```

## 目录结构

```
app/
  core/           内核：消息、循环、工具、事件、时间与 id；不碰会话文件和模型 SDK
  llm/            模型访问：litellm 客户端、消息转换、token 估算、错误分类
  store/          存储：会话文件、条目、投影
  agent/          组合层：会话、注册表、智能体清单、压缩、分支摘要、技能、转录
  resources/      随版本发布的智能体（agents/）和技能（skills/）
  settings.py     环境变量
  bootstrap.py    唯一的组装点
models.yaml       允许使用的模型和输入能力
providers.yaml    每个模型前缀的密钥变量和地址
docs/             设计文档和入门讲解
tests/            测试
```

## Docker

镜像把会话目录定在 `/sessions`，必须挂一个卷出来，否则容器一停会话就没了：

```bash
docker build -t reuben-agent .
docker run --rm -it \
  -e MODEL=deepseek/deepseek-chat \
  -e DEEPSEEK_API_KEY \
  -v "$HOME/.reuben-agent/sessions:/sessions" \
  -v "$PWD/demo.py:/app/demo.py" \
  reuben-agent python demo.py
```

`SESSIONS_DIR=/sessions` 已经写在镜像的 `ENV` 里；换成别的挂载点时用
`-e SESSIONS_DIR=/你的路径` 覆盖。智能体和技能已经打进镜像，启动时不访问网络，
也没有需要同步的技能仓库。

## 文档

- [`docs/architecture.md`](docs/architecture.md)：面向第一次接触本项目的人，按“一次对话从头到尾”
  的顺序讲解每个文件和每个类的职责。**新人先读这个。**
- [`docs/plan.md`](docs/plan.md)：结构设计、依赖规则、必须保持不变的行为清单。
- [`docs/local-runtime.md`](docs/local-runtime.md)：本地会话文件的设计和迁移记录。
- [`AGENTS.md`](AGENTS.md)：改这个仓库的代码时要遵守的规则。

## 开发

```bash
uv run pytest -q                 # 全部测试
uv run ruff check                # 代码检查
uv run ruff format --check       # 格式检查
```

测试不需要数据库或网络；会话测试在 `tmp_path` 下建真文件。

## 贡献

改动前先读 `AGENTS.md`。核心要求：分层依赖不能反向，一个新概念一个新文件，
测试先绿再提交。

## 许可证

仓库目前没有 `LICENSE` 文件。如果要对外使用，请先补一份。
