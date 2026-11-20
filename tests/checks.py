"""Checks on a stored conversation that several tests need.

They read the tree the way a reader would, so a test that grows a session can
assert the shape it promised instead of repeating the walk.
"""

from __future__ import annotations

from app.infra.session import SessionStore


async def assert_no_question_below_a_question(
    store: SessionStore, session_id: str
) -> None:
    """A question hangs off something the assistant said, or off nothing.

    This is the one shape the entry points refuse to create, so a tree that has
    it means a caller went around them. A question whose parent is a tool
    result is allowed: that is a run that stopped on its step limit, and the
    next question continues it.
    """
    entries = {entry.id: entry for entry in await store.all_entries(session_id)}
    for entry in entries.values():
        if entry.kind != "user" or entry.parent_id is None:
            continue
        parent = entries[entry.parent_id]
        assert parent.kind != "user", (
            f"question {entry.id} hangs off question {parent.id}"
        )
