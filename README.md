# reuben-agent

A small, readable agent runtime in Python. It does three things:

- **The loop** asks a model, runs the tools it asks for, and repeats until it
  stops. Streaming, cancellation, step limits, and storage are handled.
- **The transcript** is a tree of immutable entries in Postgres. The session
  remembers one entry as its current position, so a conversation can continue
  or fork below an answer.
- **The trace** is an append-only event log in the same database: what the run
  did, in order, for live rendering. The store reads it back; rendering it
  belongs with the UI.

LiteLLM is the only provider dependency, and it sits behind one adapter.

## Layout

```
app/
  agent/        the policy: loop, conversation, profiles
  core/         shared vocabulary: messages, ids, the LLM protocol
  infra/        adapters and I/O
    db.py         one connection pool + the migration runner
    migrations/   numbered SQL, applied once and recorded
    llm/          the LiteLLM adapter
    session/      the transcript
      protocol.py   what a store promises: the only type `agent/` sees
      postgres.py   the implementation
      mapper.py     every statement, and the row shape it returns
    events/       the trace
      protocol.py   what an event store promises
      postgres.py   the real one
      mapper.py     every statement, and the row shape it returns
      sink.py       the buffer: batches, drops, never blocks a run
    tools/        the tool framework: decorator, registry, base types
  config.py     environment settings, read in one place
  bootstrap.py  the composition root: build everything once
tests/          unit tests, Postgres integration tests, and the doubles
                they share (a scripted model, a dict-backed store)
scripts/        the demo
```

The rule is `agent -> core`, plus the small contracts in `infra` that it needs
(`SessionStore`, the event bus, the tool registry); `infra -> core`. Only
`bootstrap` imports the Postgres implementations. The session and event
package roots export protocols and types, not concrete adapters, so importing
`app.agent` does not load psycopg.

There is no front end in this repository yet. A web layer would call
`build_runtime()` once per process and keep `Runtime.conversation`; `say()`
and `fork()` are the two operations such a UI needs. One session runs one turn
at a time; a second call is refused while the first is running.

## Quick start

```sh
cp .env.example .env        # fill in MODEL, API_KEY, DATABASE_URL
uv sync
uv run python -m scripts.demo_session
```

`DATABASE_URL` must point at a Postgres database the user can create tables
in. Pending files in `app/infra/migrations/` are applied on startup; each one
runs once and its version is recorded in `schema_migrations`.

To use the runtime from code:

```python
import asyncio

from app.agent import AgentProfile
from app.bootstrap import build_runtime


async def main() -> None:
    runtime = await build_runtime()
    try:
        profile = AgentProfile(
            name="assistant",
            system_prompt="You are a concise assistant.",
        )
        result = await runtime.conversation.say(
            session_id="my-session",
            text="hello",
            profile=profile,
        )
        print(result.output)
    finally:
        await runtime.close()


asyncio.run(main())
```

Pass `tools=` to `build_runtime()` to register the tools the app offers.

## Tests and scripts

```sh
uv run pytest                        # Postgres tests skip if it is unreachable
uv run ruff check .
uv run ruff format --check .
uv run python -m scripts.demo_session  # a fork, printed as paths and as a tree
```

Postgres tests use `TEST_DATABASE_URL`, defaulting to
`postgresql://dev:dev@127.0.0.1:5432/reuben_agent_test`, and clear the tables
before each test.

## Two records, on purpose

`entry` is the transcript: immutable messages chained by `parent_id`, plus a
`current_entry_id` pointer that says where the next message attaches. It must
survive a crash, so a failed write fails the run.

`run_event` is the trace: `(run_id, seq)` orders it, and each row is a
best-effort record of one step. It is written in batches by a background task
and dropped rather than back-pressuring the model. Losing a trace row costs
detail, not truth. The trace is an independent log: deleting a session removes
its entries, not its events.

The two records go through the same shape — a protocol, a mapper, and a
Postgres implementation — because they are both just tables. Only the trace has
one extra file, `events/sink.py`, and that is where the difference lives: a
session write is awaited and its failure fails the run, while an event write is
buffered and a failure only increments `dropped`. The store raises either way;
the sink decides that the raise does not matter.

That gives the caller two failure shapes on purpose. A model or provider
failure is a result: `RunResult` with `stop_reason="error"`. A storage failure
raises, because the transcript cannot promise what it did not write; flattening
it into a normal result would hide that. Before it raises, the loop tries once
to put `run_failed` in the trace, so the trace does not end without a reason.
That write is as best-effort as any other trace write.

The runtime does not store `message_delta`: a delta is for live rendering, and
`message_end` already carries the full message. Pass `event_skip=()` to
`build_runtime()` when a replay really needs every token.

The ids are UUIDv7 (`app/core/ids.py`), so rows append at the end of the index
instead of scattering. Ids are chosen before a record exists, so an event can
name the entry a message becomes.

## Notes

- Migrations are numbered SQL files, applied in name order and recorded in
  `schema_migrations`. `Database.open()` takes a session-level advisory lock,
  so two processes starting together do not race. This is enough for one app;
  if the schema starts branching, Alembic is the next step.
- `Conversation` allows one run per session. A second `say()` or `fork()` while
  one is running raises `SessionBusy` instead of queueing; different sessions
  do not block each other. The guard is process-local, matching the current
  one-process runtime; a multi-process web tier will need a database lease.
- Tools run one at a time. Ordering, cancellation, and partial failures stay
  easy to reason about; nothing yet needs parallel calls.
- The loop is the only thing that decides what a message may hang off; the
  store just writes parent links. That rule lives in `agent/conversation.py`.
