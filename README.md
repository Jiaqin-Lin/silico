# reuben-agent

A small agent runtime: a provider-agnostic turn loop, a session tree, a durable
run trace, and four built-in tools. The design mirrors pi's agent layer; the
storage is Postgres instead of JSONL.

## Layout

```
app/core/     pure kernel: messages, events, the loop, Agent, tools, truncation
app/llm/      the StreamFn implementation: provider conversion, errors, estimates
app/store/    the only persistence layer: sessions, run events, leases, queues
app/agent/    composition: AgentSession, compaction, audit, reaper, skills
app/bootstrap.py  the one place that wires the layers together
```

Dependency direction is one-way and enforced by `tests/test_layers.py`:

```
settings.py -> (nothing)
core        -> core
llm         -> core
store       -> core
agent       -> core, llm, store
bootstrap   -> everything
```

## Run it

```bash
.venv/bin/python -m pytest -q
.venv/bin/ruff check
.venv/bin/ruff format --check
```

Postgres tests skip when the database is unreachable. Set `TEST_DATABASE_URL`
to point somewhere else. `tests/pg.py` opens the database and truncates tables.

The smallest real run:

```python
from app.agent import AgentConfig
from app.bootstrap import build_runtime

runtime = await build_runtime()
try:
    result = await runtime.session.say(
        session_id="demo",
        text="hello",
        config=AgentConfig(name="demo", system_prompt="Be brief."),
    )
    print(result.output)
finally:
    await runtime.close()
```

## Add a tool

One concept per file, under `app/core/tools/`. The tool declares its arguments,
how its output is truncated, and which files it touches. The last part is the
only source of a summary's file list: `agent/compaction` never looks at tool
names.

```python
# app/core/tools/word_count.py
from pydantic import BaseModel, Field

from .path import resolve_path
from .registry import ToolContext, tool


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
    path = resolve_path(args.path, ctx.cwd)
    return str(len(path.read_text(encoding="utf-8").split()))
```

Then export it from `app/core/tools/__init__.py`, add it to the default set in
`app/bootstrap.py` (the tuple with `read_tool` and friends), and add a test that
covers success, invalid arguments, and truncation.

A tool failure is ordinary output:

```python
raise ToolFailure("could not parse the file", details={"line": 3})
```

The model sees `content`; callers may also read `details`. Keep the two saying
the same thing.

## Add a hook

Hooks belong on `AgentOptions` (`app/core/agent.py`). Each one is called at one
place in `app/core/agent_loop.py`, and the call site is the contract.

Example: turn a custom message into provider input.

```python
# app/agent/context.py
async def convert_to_llm(messages: list[Message]) -> list[Message]:
    return [
        UserMessage(content=render_branch_summary(message.summary))
        if isinstance(message, BranchSummaryMessage)
        else message
        for message in messages
    ]


# app/agent/session.py (inside the Agent construction)
AgentOptions(
    ...,
    convert_to_llm=convert_to_llm,
)
```

Rules:

1. Add the field to `AgentOptions` with a docstring naming the call site.
2. Call it from `run_agent_loop`; it may observe or replace context, never
   reorder events.
3. Lock the timing in `tests/test_agent_loop.py`.
4. A hook that decides a branch returns a tagged union (`TurnDecision`,
   `ToolCallDecision`, `TurnUpdate`, ...); a hook that replaces context returns
   a new list. No boolean switches in a hook parameter.

