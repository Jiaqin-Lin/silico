"""Finish the runs whose process died: fail them, and close their tool round.

A run is dead when the store still calls it running and its session has no live
lease. Recovery takes the session lease (which bumps the fencing epoch) when the
session still exists, writes the missing tool results, closes the messages the
run never delivered, and appends the `run_failed` event that makes the run
terminal. A deleted session has no transcript to repair, but its run still gets
the terminal event. Nothing here trusts an in-memory flag: another process may
have died, and the lease row is the only evidence that it did.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pydantic import TypeAdapter

from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import (
    AssistantMessage,
    Message,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.store.events import (
    EventStore,
    RunEvent,
    RunState,
    validate_payload,
)
from app.store.input import InputStore
from app.store.lease import Lease, LeaseBusy, LeaseStore
from app.store.projection import entry_message
from app.store.session import (
    Entry,
    MessageEntry,
    SessionStore,
    UnknownEntry,
    UnknownSession,
)

logger = logging.getLogger(__name__)

_MESSAGE = TypeAdapter(Message)

_LEASE_GONE = "the run stopped before it could finish: its session lease expired"


@dataclass(frozen=True, slots=True)
class ReapedRun:
    """One recovered run: what was failed and how many calls were closed."""

    run_id: str
    session_id: str
    failed_tool_calls: int
    error_message: str


async def reap_dead_runs(
    *,
    store: SessionStore,
    leases: LeaseStore,
    inputs: InputStore,
    events: EventStore,
    ids: IdSource = DEFAULT_IDS,
    clock: Clock = SYSTEM_CLOCK,
    lease_ttl_s: float = 60.0,
) -> list[ReapedRun]:
    """Fail every running run whose lease is gone, and close its round and queue."""
    if lease_ttl_s <= 0:
        raise ValueError("lease_ttl_s must be positive")

    reaped: list[ReapedRun] = []
    for run in await events.list_running():
        if await leases.live(run.session_id) is not None:
            continue
        try:
            lease = await leases.acquire(
                run.session_id, holder=f"reaper:{run.id}", ttl_s=lease_ttl_s
            )
        except LeaseBusy:
            # Someone took it between the check and the acquire: it is alive.
            continue
        except UnknownSession:
            # The session was deleted but its run trace remains: fail the run,
            # there is no transcript left to repair.
            lease = None

        try:
            if lease is not None:
                # The dead run's messages can never be delivered; the sender
                # should see that instead of a row that waits forever.
                await inputs.abandon(run.session_id, epoch=lease.epoch)
            result = await _reap_run(
                run,
                store=store,
                events=events,
                ids=ids,
                clock=clock,
                lease=lease,
            )
        except Exception:
            logger.exception("could not reap run %s", run.id)
            continue
        finally:
            if lease is not None:
                await leases.release(lease)
        reaped.append(result)

    return reaped


async def _reap_run(
    run: RunState,
    *,
    store: SessionStore,
    events: EventStore,
    ids: IdSource,
    clock: Clock,
    lease: Lease | None,
) -> ReapedRun:
    run_events = await events.read_run(run.id)
    failed_calls = 0
    if lease is not None:
        try:
            failed_calls = await _complete_tool_round(
                run, run_events, store=store, ids=ids, clock=clock, lease=lease
            )
        except UnknownSession:
            logger.warning("session %s is gone; only the run is failed", run.session_id)

    await _append_failure(run, run_events, events=events, clock=clock)
    return ReapedRun(
        run_id=run.id,
        session_id=run.session_id,
        failed_tool_calls=failed_calls,
        error_message=_LEASE_GONE,
    )


async def _append_failure(
    run: RunState, run_events: list[RunEvent], *, events: EventStore, clock: Clock
) -> None:
    """Write the terminal event that turns a running run into a failed one."""
    steps = sum(1 for event in run_events if event.type == "turn_start")
    duration_ms = max(0.0, (clock.now() - run.started_at).total_seconds() * 1000.0)
    seq = max([run.last_seq, *(event.seq for event in run_events)]) + 1
    await events.append(
        [
            RunEvent(
                type="run_failed",
                session_id=run.session_id,
                run_id=run.id,
                seq=seq,
                payload=validate_payload(
                    "run_failed",
                    {
                        "error_message": _LEASE_GONE,
                        "error": None,
                        "steps": steps,
                        "duration_ms": duration_ms,
                    },
                ),
            )
        ]
    )


async def _complete_tool_round(
    run: RunState,
    run_events: list[RunEvent],
    *,
    store: SessionStore,
    ids: IdSource,
    clock: Clock,
    lease: Lease,
) -> int:
    pending = _last_tool_round(run_events)
    if pending is None:
        return 0

    assistant_id, assistant = pending
    path = await store.path(run.session_id)
    call_ids = {call.id for call in assistant.tool_calls}
    results = {
        entry.message.tool_call_id: entry.message
        for entry in path
        if isinstance(entry, MessageEntry)
        and isinstance(entry.message, ToolResultMessage)
        and entry.message.tool_call_id in call_ids
    }
    missing = [call for call in assistant.tool_calls if call.id not in results]
    if not missing:
        return 0

    try:
        stored = await store.get_entry(run.session_id, assistant_id)
    except UnknownEntry:
        stored = None
    if stored is not None:
        if not any(entry.id == stored.id for entry in path):
            # The session moved to another branch after the crash. Its head is
            # not where this round belongs, so leave it alone.
            logger.warning(
                "run %s belongs to an abandoned branch; leaving it alone", run.id
            )
            return 0
        if _round_is_no_longer_the_tail(path, stored):
            return 0
        messages = [_failed_result(call, clock) for call in missing]
        await store.append(
            run.session_id,
            [MessageEntry.of(message, entry_id=ids.new_id()) for message in messages],
            lease=lease,
        )
        return len(messages)

    if results:
        # Audit stores the answer before the first result, so this combination
        # cannot come from a normal crash; writing a second result for a call
        # would violate the session's tool-call identity.
        logger.warning(
            "run %s has tool results but no stored answer; leaving it alone",
            run.id,
        )
        return 0

    user_id = _run_user_id(run_events)
    if user_id is None or not path or path[-1].id != user_id:
        # The head moved after the crash. Rebuilding this round here would put
        # the old question's answer on somebody else's branch.
        logger.warning(
            "run %s no longer owns the session tail; leaving it alone", run.id
        )
        return 0

    # The answer itself was never stored: a dead process keeps it in the event
    # trace. Write it together with the result every call never produced.
    messages: list[Message] = [
        assistant,
        *[_failed_result(call, clock) for call in assistant.tool_calls],
    ]
    await store.append(
        run.session_id,
        [
            MessageEntry.of(assistant, entry_id=assistant_id),
            *[
                MessageEntry.of(_failed_result(call, clock), entry_id=ids.new_id())
                for call in assistant.tool_calls
            ],
        ],
        lease=lease,
    )
    return len(assistant.tool_calls)


def _run_user_id(run_events: list[RunEvent]) -> str | None:
    """The entry id of the question this run was started with."""
    for event in run_events:
        if event.type != "message_end":
            continue
        raw = event.payload.get("message")
        if isinstance(raw, dict) and raw.get("role") == "user":
            return str(event.payload["message_id"])
    return None


def _last_tool_round(
    run_events: list[RunEvent],
) -> tuple[str, AssistantMessage] | None:
    """The last answer the trace says called tools, with the id it was stored under."""
    pending: tuple[str, AssistantMessage] | None = None
    for event in run_events:
        if event.type != "message_end":
            continue
        raw = event.payload.get("message")
        if not isinstance(raw, dict) or raw.get("role") != "assistant":
            continue
        message = _MESSAGE.validate_python(raw)
        if isinstance(message, AssistantMessage) and message.tool_calls:
            pending = (str(event.payload["message_id"]), message)
    return pending


def _round_is_no_longer_the_tail(path: list[Entry], stored: Entry) -> bool:
    """A later question or answer means this round already finished."""
    for entry in path[path.index(stored) + 1 :]:
        message = entry_message(entry)
        if isinstance(message, (UserMessage, AssistantMessage)):
            return True
    return False


def _failed_result(call: ToolCallContent, clock: Clock) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=call.id,
        tool_name=call.name,
        content=(
            f"tool call '{call.name}' did not finish: the run ended before it "
            "produced a result. The tool was not run again."
        ),
        is_error=True,
        timestamp=clock.now(),
    )


__all__ = ["ReapedRun", "reap_dead_runs"]
