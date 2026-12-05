# silico

面向科研的本地 agent 运行时。Python 写，一个进程：模型调用、工具执行、会话文件都在本机，
不需要数据库、后台服务或网络（第一次拉依赖除外）。

一场对话：用户说 → 模型回答 → 模型要求调工具 → 程序执行 → 结果交回模型，直到它不再调
工具。过程写进本地 `.jsonl`，条目构成一棵树，可以回看、接着聊、从旧位置分叉。

桌面窗口用 pywebview，页面是 `app/ui/assets/` 里的原生 HTML/CSS/JS。没有构建步骤，也没有
单独的前端进程；`silico-ui` 启动 Python 进程后直接加载这些文件，改完重开窗口即可。

## 运行

需要 Python 3.13+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
uv run silico-ui
```

这就是全部：`uv sync` 装依赖，`uv run silico-ui` 打开桌面窗口。没有 npm、dev server 或
要连的端口。

第一次打开：

1. 选一个智能体。
2. 点“添加工作目录”，选一个项目目录；会话按工作目录分组。
3. 点右上角设置（或侧栏“API Key 设置”）保存要用的 Provider Key。
4. 在输入框开始对话。

窗口用系统 WebView：macOS 自带；Windows 需要 WebView2；Linux 需要先装好 GTK/WebKitGTK
和 PyGObject（见 pywebview 文档）。只跑脚本、不需要窗口时，见下面的 Python API。

界面本地存储写在 `~/.silico/ui`，会话在 `~/.silico/sessions`，API Key 单独在
`~/.silico/provider-keys.json`。

## 配置

没有环境变量。只有三样东西可配：

| 配置 | 谁改 | 在哪 |
|---|---|---|
| 允许哪些模型（含能否看图） | 开发者 | `models.yaml` |
| Provider 前缀、是否需要 Key、端点 | 开发者 | `providers.yaml` |
| API Key | 用户 | 设置页 → `~/.silico/provider-keys.json` |

两个 YAML 跟着代码走，启动时从仓库根目录读，和从哪个目录启动无关。

```yaml
# models.yaml
models:
  deepseek/deepseek-flash:
    input: [text, image]

# providers.yaml
providers:
  deepseek:
    base_url: https://api.deepseek.com/v1
  openai: {}
  anthropic: {}
```

`models.yaml` 是允许使用的模型清单，也是“能不能看图”的唯一来源。`providers.yaml` 只声明
前缀对应哪个 Provider、要不要 Key、请求发到哪；前缀不在表里或没填 Key，调用时才报错，不会
回退到别的 Provider。`requires_key: false` 给不用鉴权的本地服务用；`base_url` 只在
LiteLLM 不认识端点或要覆盖默认地址时写。

默认模型是 `models.yaml` 里有 Key 的第一个。脚本里要用别的，传
`Settings(model="deepseek/deepseek-flash")`，不要设环境变量。

## 特性

- 模型：LiteLLM 接多家 Provider；会话中可以切模型和思考强度，选择写进会话文件。
- Agent Loop：多轮工具调用，工具串行执行；内置 `read`、`write`、`edit`、`bash`。
- 会话：一个会话一个只追加的 JSONL，条目是一棵树；同一会话跨进程只允许一个写入者；会话
  属于 `(工作目录, 智能体)`。
- 分叉与压缩：叶子指针可以移到任何一条说完的 AI 回复；离开的分支可以摘要后带回。请求前
  超过阈值自动压缩，模型报溢出或输出截断时压缩后重试；也能手动压缩。
- 智能体与技能：智能体是随版本发布的 YAML，配置系统提示词、tools/skills 白名单和上下文
  参数；技能是 Markdown，系统提示词里只有目录，模型按需 `read` 全文。
- 插话：`steer()` 让运行中的一轮在下一步后看到新消息，`follow_up()` 让要停下的 Run 再走
  一轮。
- 图片：粘贴、拖入或点回形针；写入前统一转格式、压尺寸、限大小。模型不支持图片时换成文字
  占位，历史里的图片不丢。
- 事件：运行过程产生带类型的 `AgentEvent`，用 `subscribe()` 订阅；事件不落盘，会话文件里
  只有 entry。

## Python API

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
    finally:
        await runtime.close()


asyncio.run(main())
```

```bash
uv run python demo.py
```

会话写在 `~/.silico/sessions/`。接着聊、切分支、手动压缩、插话、发图片、订阅事件、读记录、
自定义工作流，见 [`docs/python-api.md`](docs/python-api.md)。

## 目录与依赖

```
app/
  core/           内核：消息、循环、工作流、工具、事件、时钟与 id
  llm/            模型客户端、消息转换、token 估算、错误分类
  store/          会话文件、条目、投影
  agent/          会话、注册表、智能体、压缩、分支摘要、技能
  resources/      随版本发布的 agents/ 和 skills/
  ui/             桌面窗口、桥接、静态页面
  settings.py     部署参数
  bootstrap.py    唯一的组装点
models.yaml       允许的模型和输入能力
providers.yaml    模型前缀的端点、是否需要 Key
tests/            测试
```

依赖只能从内向外：`settings.py` → `core/` → (`llm/`, `store/`) → `agent/` →
`bootstrap.py`；`ui/` 在外层。`app/core` 不认识会话文件和模型 SDK；会话文件只有
`app/store/session_file.py` 碰。详细规则在 [`AGENTS.md`](AGENTS.md)。

## 开发

```bash
uv run pytest -q                # 全部测试
uv run ruff check               # 代码检查
uv run ruff format --check      # 格式检查（含 Markdown 里的 Python 代码块）
```

测试不连数据库、不访问网络；会话测试在 `tmp_path` 下建真文件。

## 其它

- [`AGENTS.md`](AGENTS.md)：改这个仓库的规则。
- [`docs/python-api.md`](docs/python-api.md)：Python API、工作流和常用操作的完整示例。
- [`docs/research-agents.md`](docs/research-agents.md)：四个科研智能体的业务需求记录（尚未
  实现）。
- 仓库目前没有 `LICENSE`，对外使用前补一份。
