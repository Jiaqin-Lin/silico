# reuben-agent

一个用 Python 写的小型对话代理（agent）运行环境。

它负责跑完这样一件事：用户说一句话 → 模型回答 → 模型要求调用工具 → 程序执行工具 →
把结果交回模型 → 模型继续回答，直到模型不再要求调用工具。对话内容和运行过程都写进
PostgreSQL，可以事后回看。

内核（`app/core`）不认识数据库，也不认识模型 SDK，可以用假模型单独跑完一场对话；
存储、模型访问、会话管理分别放在另外三层。

## 能力

| 能力 | 说明 |
| --- | --- |
| 多轮工具调用 | 内置 `read`、`write`、`edit`、`bash` 四个工具，模型按需调用 |
| 会话记录 | 对话按“条目”存进数据库，条目构成一棵树，可以在旧位置重开分支 |
| 运行记录 | 每次运行的关键步骤都记成事件，按顺序入库，可回放 |
| 单写者 | 同一个会话同一时间只允许一个进程写；租约和代次（epoch）保证旧进程写不进来 |
| 跨进程插话 | `steer` / `follow_up` 两种消息存在数据库里，别的进程跑着的对话也能读到 |
| 自动压缩 | 上下文接近模型上限时，先把旧对话摘要成一段，再继续 |
| 失败重试 | 模型输出被截断或上下文超长时，压缩后只重试一次 |
| 分支摘要 | 切回旧位置时，可以选择把离开的那段对话摘要成一段 |
| 崩溃恢复 | 启动时扫描“记录里还在运行、但租约已过期”的运行，判为失败并补上缺失的工具结果 |
| 技能 | 从目录加载 Markdown 技能说明，注入提示词；模型也可以自己读取技能文件 |

## 不做什么

- 不提供命令行界面、HTTP 服务或终端界面。目前它是一组可导入的库。
- 不做并行工具调用。工具一次只跑一个。
- 不接 MCP、插件、扩展。
- 不做 YAML 工作流、流程图、节点编排。
- 不保存逐字的流式片段。默认只把关键事件写进数据库（见 `bootstrap.py` 的 `event_skip`）。

## 环境要求

- Python 3.13 或更高版本
- PostgreSQL 12 或更高版本（启动时自动执行 `app/store/migrations/` 里的建表脚本）
- [uv](https://docs.astral.sh/uv/)（用来装依赖；也可以直接用 pip）

## 快速开始

1. 准备一个空数据库：

   ```bash
   createdb reuben_agent
   ```

2. 安装依赖：

   ```bash
   uv sync
   ```

3. 复制配置并填写：

   ```bash
   cp .env.example .env
   ```

   `.env` 里至少要填 `DATABASE_URL`、`MODEL`，以及 `MODEL` 所属 provider 的密钥
   （默认那行是 `DEEPSEEK_API_KEY`）。`MODEL` 是 litellm 的模型名，斜杠前面那段
   决定用 `providers.yaml` 里的哪个 provider：`deepseek/deepseek-chat` 读
   `DEEPSEEK_API_KEY`、走 `https://api.deepseek.com/v1`。换模型时密钥跟着换，
   不需要改别的。

4. 写一个脚本跑一场对话（存成 `demo.py`）：

   ```python
   import asyncio

   from app.agent import load_agent_config
   from app.bootstrap import build_runtime


   async def main() -> None:
       runtime = await build_runtime()
       try:
           result = await runtime.session.say(
               session_id="demo",
               text="用一句话说明这个仓库是做什么的",
               config=load_agent_config("agents/example.yaml"),
           )
           print(result.output)
           print(f"用了 {result.steps} 步，停止原因：{result.stop_reason}")
       finally:
           await runtime.close()


   asyncio.run(main())
   ```

   ```bash
   uv run python demo.py
   ```

`build_runtime()` 会打开数据库连接池、执行未应用的迁移、组装存储和事件写入器，
并把上次进程没跑完的运行清理掉（返回值里的 `recovered`）。

## 配置

`Settings`（`app/settings.py`）从环境变量读取配置：

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | 是 | 会话和事件所在的数据库，例如 `postgresql://dev:dev@127.0.0.1:5432/reuben_agent` |
| `MODEL` | 是 | 默认模型名，交给 litellm；代理配置里也可以单独指定 |
| `PROVIDERS_FILE` | 否 | provider 表的位置，默认 `providers.yaml` |
| `SKILLS_DIR` | 否 | 技能目录；代理配置里声明了技能时必须设置 |
| `TEST_DATABASE_URL` | 否 | 测试用数据库，默认 `postgresql://dev:dev@127.0.0.1:5432/reuben_agent_test` |
| `DEEPSEEK_API_KEY` 等 | 视服务而定 | `providers.yaml` 里 `api_key_env` 点名的变量，一个 provider 一个 |

### provider 和密钥

仓库里的 `providers.yaml` 是“模型前缀 → 密钥和地址”的表，`LLMClient` 按模型名的前缀
查表：`deepseek/deepseek-chat` 用 `deepseek` 那一条，`openai/gpt-4o-mini` 用 `openai`
那一条。所以改 YAML 里的 `model` 就等于连密钥一起换，不会出现“换了模型、还在用上一个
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
  provider 的 key。这种情况会在启动时（默认模型）或第一次请求时（YAML 指定的模型）
  抛 `ConfigError`，不会静默发出签名错误的请求。

每个代理自己的配置写在 YAML 里（见 `agents/example.yaml`），由
`app/agent/config.py::load_agent_config` 读取，字段包括 `name`、`system_prompt`、
`tools`、`skills`、`max_steps`、`model`、`temperature`、`max_tokens`、
`context_window`、`reserve_tokens`、`keep_recent_tokens`。写错的键会直接报错，不会被忽略。

## 常用操作

下面的片段假设 `runtime` 已经建好，`config` 来自 `load_agent_config(...)`。

**继续同一场会话**：用同一个 `session_id` 再调一次 `say()`。程序会从当前分支的末尾接着聊。

**切回旧位置并开新分支**：

```python
config = load_agent_config("agents/example.yaml")
entries = await runtime.store.path("demo")
answers = [entry for entry in entries if entry.kind == "assistant"]

forked = await runtime.session.fork(
    session_id="demo",
    from_entry_id=answers[-2].id,  # 只能从说完话的 assistant 消息 fork
    text="换个角度再解释一次",
    config=config,
    summarize=True,  # 把离开的那段对话摘要后带回来；默认不摘要
)
print(forked.run.output)
print(forked.summary_entry_id, forked.summary_error)
```

两条拒绝规则都在写入之前生效，会话原封不动：

- 只能从说完话的 assistant 消息 fork；用户消息、带 `tool_calls` 的回答、工具结果都会抛
  `CannotFork`。
- 如果目标就是当前分支的末尾，那就没有“离开的分支”可摘要，`summarize=True` 会抛
  `NothingToSummarize`；这种情形本来就和 `say()` 一样，直接 `say()` 即可。

**手动压缩**（不等上下文超限）：

```python
result = await runtime.session.compact(session_id="demo", config=config)
print(result.tokens_before, "->", result.tokens_after)
```

**在运行中插话**：`steer()` 让正在跑的对话在下一步之后看到你的消息；`follow_up()`
让它在本来要停下来时再多做一轮。两者都写数据库，所以可以从另一个进程调用。
它们返回这条消息的 id，之后可以用 `input_state()` 查它到底被答了没有：

```python
steer_id = await runtime.session.steer("demo", "顺便看一下 README 里有没有过时的命令")
follow_up_id = await runtime.session.follow_up("demo", "最后用中文总结一下")

# 那场运行结束之后
state = await runtime.session.input_state("demo", follow_up_id)
print(state.status, state.reason)  # done None / unanswered max_steps
```

`status` 依次是 `queued`（还在等）、`placed`（已经放进某一轮）、`done`（答了）、
`unanswered`（没答，`reason` 说为什么）。

**读出记录**（`result` 是 `say()` 的返回值）：

```python
entries = await runtime.store.path("demo")  # 当前分支的条目，按顺序
events = await runtime.event_store.read_run(result.run_id)  # 这次运行的事件
```

## 目录结构

```
app/
  core/           内核：消息、循环、工具、事件、时间与 id；不碰数据库和模型 SDK
  llm/            模型访问：litellm 客户端、消息转换、token 估算、错误分类
  store/          存储：会话条目、租约、插话队列、运行事件、数据库迁移
  agent/          组合层：会话管理、压缩、分支摘要、技能、审计、崩溃恢复
  settings.py     环境变量
  bootstrap.py    唯一的组装点
agents/           代理配置示例（YAML）
docs/             设计文档和入门讲解
tests/            测试
```

## 文档

- [`docs/architecture.md`](docs/architecture.md)：面向第一次接触本项目的人，按“一次对话从头到尾”
  的顺序讲解每个文件和每个类的职责。**新人先读这个。**
- [`docs/plan.md`](docs/plan.md)：结构设计、依赖规则、必须保持不变的行为清单。
- [`AGENTS.md`](AGENTS.md)：改这个仓库的代码时要遵守的规则。

## 开发

```bash
uv run pytest -q                 # 全部测试
uv run ruff check                # 代码检查
uv run ruff format --check       # 格式检查
```

依赖数据库的测试在连不上 PostgreSQL 时会自动跳过，不会失败。想跑它们，先建好
`reuben_agent_test` 数据库（或设置 `TEST_DATABASE_URL`）：

```bash
createdb reuben_agent_test
uv run pytest -q tests/test_postgres_run.py
```

## 贡献

改动前先读 `AGENTS.md`。核心要求：分层依赖不能反向，一个新概念一个新文件，
测试先绿再提交。

## 许可证

仓库目前没有 `LICENSE` 文件。如果要对外使用，请先补一份。
