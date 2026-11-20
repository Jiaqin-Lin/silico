"""Run one conversation into Postgres: one answer, then three paths below it.

    uv run python -m scripts.demo_session

The model is scripted, so this needs no network and costs nothing: it shows the
storage, not the model.

The story is the shape a fork is for. One question is answered, and from that
answer three different places are asked about. The three questions sit beside
each other below the same answer -- none of them is the parent of another, and
each path is a transcript the model could have been given on its own.

The printed order is: the paths written out (what a reader wants), then the
tree (the storage shape), then the trace of two runs. The tables are `session`,
`entry` and `run_event`; the queries at the end read them without a UI.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, Field

from app.agent import AgentProfile
from app.bootstrap import build_runtime
from app.core.ids import new_id
from app.core.messages import (
    AssistantMessage,
    Delta,
    Message,
    TextContent,
    ThinkingContent,
    ToolCallContent,
)
from app.infra.db import Database
from app.infra.session import Entry, SessionStore
from app.infra.tools import ToolContext, ToolRegistry, tool

CHUNK = 14
CLOCK = {
    "here": "09:00",
    "tokyo": "18:00",
    "paris": "10:00",
    "new york": "04:00",
}


class ClockArgs(BaseModel):
    place: str = Field(default="here", description="Which clock to read")


@tool(ClockArgs, name="now", description="Read a clock", timeout_s=5.0)
def now(args: ClockArgs, ctx: ToolContext) -> str:
    return CLOCK.get(args.place.lower(), "unknown place")


class Scripted:
    """Answers with prepared messages, streamed in pieces like a real model."""

    model = "scripted-model"

    def __init__(self, replies: list[AssistantMessage]) -> None:
        self._replies = list(replies)
        self.requests: list[list[Message]] = []

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AssistantMessage:
        self.requests.append(list(messages))
        reply = self._replies.pop(0)
        on_delta = kwargs.get("on_delta")
        for block in reply.content:
            if isinstance(block, ThinkingContent):
                kind, text = "thinking", block.thinking
            elif isinstance(block, TextContent):
                kind, text = "text", block.text
            else:
                continue
            for piece in _pieces(text):
                await on_delta(Delta(kind=kind, text=piece))
        return reply


def _pieces(text: str) -> list[str]:
    return [text[index : index + CHUNK] for index in range(0, len(text), CHUNK)]


def short(identifier: str) -> str:
    """Enough of an id to tell rows apart in a terminal.

    The front is the time, which is the same for everything in one run, so the
    random tail is what makes these readable.
    """
    return f"{identifier[:8]}-{identifier[-4:]}"


def clock_round(
    *, place: str, thinking: str, intro: str, answer: str
) -> list[AssistantMessage]:
    """One question answered with the clock: think, say what, call, then report."""
    return [
        AssistantMessage(
            content=[
                ThinkingContent(thinking=thinking),
                TextContent(text=intro),
                ToolCallContent(
                    id=f"call_{place.replace(' ', '_')}",
                    name="now",
                    arguments={"place": place},
                ),
            ],
            model="scripted-model",
            stop_reason="tool_use",
        ),
        AssistantMessage(content=[TextContent(text=answer)], model="scripted-model"),
    ]


PATHS = [
    (
        "And in Tokyo?",
        clock_round(
            place="tokyo",
            thinking="Tokyo is another clock, and the tool takes a place.",
            intro="Checking Tokyo.",
            answer="It is six in the evening in Tokyo.",
        ),
    ),
    (
        "And in Paris?",
        clock_round(
            place="paris",
            thinking="Paris is another clock, one hour ahead of here.",
            intro="Checking Paris.",
            answer="It is ten in the morning in Paris.",
        ),
    ),
    (
        "And in New York?",
        clock_round(
            place="new york",
            thinking="New York is another clock, five hours behind here.",
            intro="Checking New York.",
            answer="It is four in the morning in New York.",
        ),
    ),
]


async def main() -> None:
    # The tail of a new id is random; the front is a timestamp and would be the
    # same for every demo run.
    session_id = f"demo-{new_id()[-8:]}"
    profile = AgentProfile(
        name="demo",
        system_prompt="You answer in one short sentence.",
        tools=["now"],
        max_steps=3,
    )
    model = Scripted(
        clock_round(
            place="here",
            thinking="The user asked for the time. I have a tool for that.",
            intro="Let me check the clock.",
            answer="It is nine in the morning here.",
        )
        + [reply for _, replies in PATHS for reply in replies]
    )
    runtime = await build_runtime(
        llm=model,
        tools=ToolRegistry([now]),
        event_flush_interval_s=0.1,
    )
    store = runtime.store

    try:
        first = await runtime.conversation.say(
            session_id=session_id,
            text="What time is it here?",
            profile=profile,
        )

        # Every question below hangs off the same answer. The first `fork` lands
        # where the conversation already is; the second and third are what turn
        # that one continuation into three separate paths.
        answer = (await store.path(session_id))[-1].id
        runs = [first.run_id]
        last_context: list[Message] = []
        for text, _ in PATHS:
            # Each run makes two requests (the tool call, then the answer), so the
            # context of this run is the last request that is not consumed yet.
            start = len(model.requests)
            result = await runtime.conversation.fork(
                session_id=session_id,
                from_entry_id=answer,
                text=text,
                profile=profile,
            )
            runs.append(result.run_id)
            last_context = model.requests[start]

        await runtime.sink.flush()
        tree = await store.all_entries(session_id)
        current = (await store.get(session_id)).current_entry_id
        events = await _events(runtime.database, session_id)

        print(f"session {session_id}")
        print("one question answered, then three places asked from that answer\n")
        await print_paths(session_id, store, current)
        print_tree(tree, current)
        print_context("last path", last_context)
        print("  (the other two paths are not here: they are not on this path)\n")
        print_runs(runs[0], runs[-1], events)
        print_queries(session_id)
    finally:
        await runtime.close()


async def print_paths(
    session_id: str,
    store: SessionStore,
    current: str | None,
) -> None:
    """Write each path out. The shared part is printed once, then the tails."""
    tree = await store.all_entries(session_id)
    parents = {entry.parent_id for entry in tree if entry.parent_id}
    leaves = [entry for entry in tree if entry.id not in parents]

    paths: list[list[Entry]] = []
    for leaf in leaves:
        paths.append(await store.path(session_id, up_to=leaf.id))

    shared = 0
    while (
        shared < min(len(path) for path in paths)
        and len({path[shared].id for path in paths}) == 1
    ):
        shared += 1

    print("every path starts the same way:")
    for entry in paths[0][:shared]:
        print(f"  {short(entry.id)} {describe(entry)}")
    print(f"  -> this answer is where the {len(paths)} paths split\n")

    for number, path in enumerate(paths, 1):
        tail = path[shared:]
        mark = "   <- current" if path[-1].id == current else ""
        print(f"path {number} (ends at {short(path[-1].id)}){mark}")
        for entry in tail:
            print(f"  {short(entry.id)} {describe(entry)}")
        print()


def print_tree(tree: list[Entry], current: str | None) -> None:
    """The storage shape: who is whose parent. Read the paths above for meaning."""
    print("the tree (structure only: a child hangs off the line above it)\n")

    children: dict[str | None, list[Entry]] = {}
    for entry in tree:
        children.setdefault(entry.parent_id, []).append(entry)

    def walk(parent: str | None, depth: int) -> None:
        for entry in children.get(parent, []):
            notes = []
            if len(children.get(entry.id, [])) > 1:
                notes.append(f"fork: {len(children[entry.id])} children")
            if entry.id == current:
                notes.append("current")
            suffix = f"   <- {', '.join(notes)}" if notes else ""
            print(f"{'  ' * depth}{short(entry.id)} {describe(entry)}{suffix}")
            walk(entry.id, depth + 1)

    walk(None, 0)
    print()


def describe(entry: Entry) -> str:
    message = entry.message
    if message.role == "user":
        return f"user      {message.content}"
    if message.role == "assistant":
        parts = []
        if message.thinking:
            parts.append(f"thinking {len(message.thinking)} chars")
        parts.extend(
            f"call {call.name}({call.arguments})" for call in message.tool_calls
        )
        if message.text:
            parts.append(f"text {message.text!r}")
        return f"assistant {'; '.join(parts) or '(empty)'}"
    if message.role == "toolResult":
        flag = " (error)" if message.is_error else ""
        return f"tool      {message.tool_name} -> {message.content!r}{flag}"
    return message.role


def print_context(label: str, messages: list[Message]) -> None:
    """What the model was given on the first request of a run."""
    print(f"what the model was given on the {label}'s first request:")
    for message in messages:
        if message.role in {"system", "user"}:
            body = message.content
        elif message.role == "assistant":
            body = message.text
        else:
            body = message.tool_name
        print(f"  {message.role:<10} {body}")
    print()


def print_runs(first_run: str, last_run: str, events: list[dict[str, Any]]) -> None:
    for label, run_id in (("first", first_run), ("last", last_run)):
        rows = [event for event in events if event["run_id"] == run_id]
        print(f"the {label} run: {len(rows)} events, {_ms(rows)} ms")
        for event in rows:
            print(f"  {event['seq']:>3} {event['type']:<15} {detail(event)}")
        print()


def detail(event: dict[str, Any]) -> str:
    payload = event["payload"]
    if event["type"] == "run_started":
        request = payload["request"]
        start = payload["current_entry_id"]
        return (
            f"model={request['model']} tools={request['tools']} "
            f"from={short(start) if start else '(new session)'}"
        )
    if event["type"] in {"message_start", "message_end"}:
        return f"step={payload['step']} entry={short(payload['message_id'])}"
    if event["type"] == "message_delta":
        return f"{payload['kind']}: {payload['delta']!r}"
    if event["type"] == "tool_started":
        return f"{payload['tool_name']}({payload['arguments']})"
    if event["type"] == "tool_finished":
        return (
            f"{payload['tool_name']} -> {payload['content']!r} "
            f"in {payload['duration_ms']:.1f} ms"
        )
    if event["type"] == "turn_end":
        return f"step={payload['step']} stop_reason={payload['stop_reason']}"
    if event["type"] == "run_finished":
        return f"{payload['stop_reason']}, {payload['steps']} steps"
    if event["type"] == "run_failed":
        return payload["error_message"]
    if event["type"] == "run_cancelled":
        return f"cancelled after {payload['steps']} steps, {payload['output']!r}"
    return ""


def _ms(rows: list[dict[str, Any]]) -> str:
    last = rows[-1]["payload"] if rows else {}
    value = last.get("duration_ms")
    return f"{value:.1f}" if isinstance(value, (int, float)) else "?"


def print_queries(session_id: str) -> None:
    print("read it yourself:")
    print(
        '  psql "$DATABASE_URL" -c '
        f"\"select kind, left(payload->>'content', 40) from entry "
        f"where session_id = '{session_id}' order by created_at\""
    )
    print(
        '  psql "$DATABASE_URL" -c '
        f'"select seq, type, payload from run_event '
        f"where session_id = '{session_id}' order by created_at, seq limit 20\""
    )


async def _events(database: Database, session_id: str) -> list[dict[str, Any]]:
    async with database.connection() as connection:
        cursor = await connection.execute(
            "select run_id, seq, type, payload from run_event "
            "where session_id = %s order by created_at, seq",
            (session_id,),
        )
        return list(await cursor.fetchall())


if __name__ == "__main__":
    asyncio.run(main())
