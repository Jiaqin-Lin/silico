# Development Rules

本文件是写代码前的约束。结构目标见 `docs/plan.md` §3，依赖方向见 §4。

## 结构

- 一个概念一个文件，文件按概念命名，不按大小拆。同一个文件里出现第二个概念就拆。
- 依赖只能单向：`core` 不知道 `store`、`agent`、`llm`；`store` 不知道 `agent`；
  `agent` 只依赖 `core`、`llm`、`store`。`bootstrap.py` 是唯一组装点。
- `app/core` 不连数据库。`Agent` 必须能用假 `stream_fn` + 假订阅者单独跑完一场 run。
- 存储只有一层：`app/store`。其它包不拼 SQL，不碰 psycopg。
- `app/agent` 只依赖 `core.llm.StreamFn` 协议，不 import `app.llm.litellm`。

## 代码

- 每个导出函数/类有一行 docstring，说明它做什么或保证什么；不写废话。
- 不用布尔开关参数改变行为。要分支就拆成两个函数，或用 tagged union 表达意图。
- 状态与结果用 tagged union：`type`/`stop_reason`/`kind` 字段决定分支，不用
  `isinstance` 之外的可选字段瞎猜。`isinstance` 只用于消息联合类型。
- 短函数单一职责。约 40 行需要理由；一个 `match` 分支覆盖 tagged union 不算长。
- 上下文放最后：必填参数、`context`/`ctx`、可选参数。
- 不重复写同样的几行。内联只有一处调用的单行 helper。
- 注释只解释非显然的 why（成本、竞态、定下的规则），不复述下一行做了什么。
- 错误：工具失败返回 `is_error=True` 的结果；模型错误编码在 `AssistantMessage.stop_reason`；
  基础设施错误往上抛，由 `AgentSession` 收尾成 `run_failed`。

## 测试

- 一个源文件对应一个测试文件；不变量按 §6.3 命名，测试名能读懂。
- 先跑 `pytest` 和 `ruff check`，再提交。每个阶段单独提交，不跨阶段混改。
- 需要 Postgres 的测试用 `tests/pg.py`，数据库不在时 skip，不是 fail。
- 现有测试是行为契约。重构可以改构造方式，不改被验证的行为。

## 命令

```bash
.venv/bin/python -m pytest -q
.venv/bin/ruff check
.venv/bin/ruff format --check
```

## 新增一个工具

1. 在 `app/core/tools/` 下建文件，定义 `Args(BaseModel)` 和用 `@tool` 装饰的 handler。
2. 声明 `truncate`（`"head"` / `"tail"` / `"none"`）和 `resources(args)`（读过/改过的文件）。
3. 在 `app/bootstrap.py` 的默认注册表里加上它。
4. 在 `tests/` 里加一个测试文件，覆盖成功、参数错误、截断三种情况。

```python
class WordCountArgs(BaseModel):
    path: str = Field(description="File to count")


@tool(
    WordCountArgs,
    name="word_count",
    description="Count the words in a file",
    timeout_s=10.0,
    truncate="head",
    resources=lambda args: ([args.path], []),
)
def word_count(args: WordCountArgs, ctx: ToolContext) -> str:
    """Count the words in one UTF-8 file."""
    return str(len(resolve_path(args.path, ctx.cwd).read_text().split()))
```

`resources` 是摘要资源清单的唯一来源；`agent/compaction` 不按工具名猜读过什么。失败用
`ToolFailure(content, details=...)`，让 `details` 与模型看到的文本说同一件事。

## 新增一个钩子

1. 在 `app/core/agent.py` 的 `AgentOptions` 里加字段，docstring 写明调用点。
2. 在 `app/core/agent_loop.py` 的对应位置调用它；钩子只能观察或替换上下文，不能改事件顺序。
3. 会改变流程的钩子返回 tagged union（`TurnDecision` / `ToolCallDecision` / `TurnUpdate`）；
   替换上下文的钩子返回新的 `list`。不加布尔开关参数。
4. 在 `tests/test_agent_loop.py` 里锁住调用时机。

```python
# app/agent/context.py
async def convert_to_llm(messages: list[Message]) -> list[Message]:
    return [
        UserMessage(content=render_branch_summary(message.summary))
        if isinstance(message, BranchSummaryMessage)
        else message
        for message in messages
    ]


# 组装点
AgentOptions(..., convert_to_llm=convert_to_llm)
```
