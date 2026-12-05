"""A transport-free API for the desktop window.

Every method is async and every value is JSON-ready, so the pywebview bridge is
a thin synchronous wrapper and tests can drive the same service without a
window. Events are queued, not pushed: the page polls the queue, which keeps GUI
threading out of the runtime.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from app.agent import AgentSession, CompactionNotice
from app.agent.compaction import collect_branch_entries
from app.agent.session import (
    CompactionPreview,
    ContextStats,
    RunResult,
    is_branch_point,
)
from app.agent.skills import Skill
from app.bootstrap import Runtime
from app.core.events import AgentEvent
from app.core.llm import THINKING_LEVELS
from app.core.messages import ImageContent
from app.llm.estimate import estimate_message_tokens
from app.store import (
    Entry,
    SessionRecord,
    UnknownEntry,
)
from app.store.projection import entry_message

from .view import entry_rows, session_title, transcript_view

EVENT_QUEUE_LIMIT = 20_000
BRANCH_PREVIEW_ENTRIES = 8


class UiService:
    """One window's current session, its snapshots, and its event queue."""

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime
        self._session: AgentSession | None = None
        self._unsubscribe_agent: Callable[[], None] | None = None
        self._unsubscribe_compaction: Callable[[], None] | None = None
        self._events: deque[dict[str, Any]] = deque()
        self._events_lock = threading.Lock()
        self._sequence = 0

    async def bootstrap(self) -> dict[str, Any]:
        """Everything a picker needs before a session exists."""
        return {
            "agents": [
                {
                    "id": agent.id,
                    "name": agent.name,
                    "description": agent.description,
                }
                for agent in self._runtime.agents.list()
            ],
            "models": self._models(),
            "providers": [asdict(option) for option in self._runtime.provider_options],
            "key_store_error": self._runtime.key_store_error,
            "thinking_levels": list(THINKING_LEVELS),
        }

    async def save_api_key(self, provider: str, key: str) -> dict[str, Any]:
        """Store a provider key locally and refresh models without restarting."""
        if self._session is not None and self._session.is_running:
            raise ValueError("这一轮还在运行，结束后再修改 API Key")
        self._runtime.set_provider_key(provider, key)
        if self._session is not None:
            stats = await self._session.context_stats()
            if not self._runtime.model_available(stats.model):
                available = [
                    option.model
                    for option in self._runtime.model_options
                    if option.available
                ]
                if available:
                    await self._session.set_model(available[0])
        return {
            "bootstrap": await self.bootstrap(),
            "state": await self.state() if self._session is not None else None,
        }

    async def list_sessions(self, cwd: str, agent: str | None = None) -> list[dict]:
        """This workspace's sessions, newest first, titled by their first question."""
        path = _existing_workspace(cwd)
        records = await self._runtime.store.list(cwd=str(path), agent=agent or None)
        return [self._record_view(record) for record in records]

    async def list_projects(self, agent: str) -> list[dict[str, Any]]:
        """Every workspace with sessions for this agent, newest activity first."""
        groups: list[dict[str, Any]] = []
        for cwd in await self._runtime.store.workspaces(agent=agent):
            records = await self._runtime.store.list(cwd=cwd, agent=agent)
            if not records:
                continue
            groups.append(
                {
                    "path": cwd,
                    "name": Path(cwd).name or cwd,
                    "sessions": [self._record_view(record) for record in records],
                    "updated_at": _stamp(records[0].updated_at),
                }
            )
        groups.sort(
            key=lambda group: (group["updated_at"], group["path"]), reverse=True
        )
        return groups

    async def workspace(self, path: str) -> dict[str, str]:
        """Validate an absolute directory and return its display name."""
        resolved = _workspace(path)
        return {
            "path": str(resolved),
            "name": resolved.name or str(resolved),
        }

    async def create_session(self, agent_id: str, cwd: str) -> dict:
        """Start a session in `cwd` and make it this window's current one."""
        path = _existing_workspace(cwd)
        session = await self._runtime.registry.create(agent_id=agent_id, cwd=str(path))
        self._use(session)
        return await self.state()

    async def open_session(self, cwd: str, session_id: str) -> dict:
        """Open an existing session in its own workspace and show it."""
        path = _existing_workspace(cwd)
        session = await self._runtime.registry.open(
            cwd=str(path), session_id=session_id
        )
        self._use(session)
        return await self.state()

    async def state(self) -> dict[str, Any]:
        """The current conversation, its entries, and the numbers around it."""
        session = self._require_session()
        entries = await self._runtime.store.path(session.id)
        skills = await session.skills()
        stats = await session.context_stats()
        preview = await session.compaction_preview()
        record = await self._runtime.store.find(cwd=session.cwd, session_id=session.id)
        title = session_title(
            record.name if record is not None else None,
            record.first_user_text if record is not None else None,
        )
        return {
            "session": {
                "id": session.id,
                "agent": session.agent_id,
                "cwd": session.cwd,
                "title": title,
                "name": record.name if record is not None else None,
                "created_at": _stamp(record.created_at) if record else None,
                "updated_at": _stamp(record.updated_at) if record else None,
            },
            "running": session.is_running,
            "model": stats.model,
            "thinking_level": stats.thinking_level,
            "context": _context_view(stats),
            "skills": [_skill_view(skill) for skill in skills],
            "models": self._models(),
            "messages": transcript_view(entries, skills=skills, cwd=session.cwd),
            "entries": entry_rows(entries, skills=skills, cwd=session.cwd),
            "compaction": _preview_view(preview),
            "leaf_id": entries[-1].id if entries else None,
        }

    async def say(
        self,
        text: str,
        skill: str | None = None,
        images: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Answer one message and return the run plus the new snapshot."""
        session = self._require_session()
        await self._require_model_key(session)
        result = await session.say(text or "", skill=skill, images=_images(images))
        return {"run": _run_view(result), "state": await self.state()}

    async def steer(
        self,
        text: str,
        images: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        """Queue a message for the running turn."""
        session = self._require_session()
        input_id = await session.steer(text or "", images=_images(images))
        return {"id": input_id}

    async def follow_up(
        self,
        text: str,
        images: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        """Queue a message for when the running turn would stop."""
        session = self._require_session()
        input_id = await session.follow_up(text or "", images=_images(images))
        return {"id": input_id}

    async def input_state(self, input_id: str) -> dict[str, Any]:
        """What became of one queued steering or follow-up message."""
        session = self._require_session()
        item = await session.input_state(input_id)
        return {
            "id": item.id,
            "kind": item.kind,
            "content": item.content,
            "status": item.status,
            "reason": item.reason,
            "enqueued_at": _stamp(item.enqueued_at),
            "taken_at": _stamp(item.taken_at) if item.taken_at else None,
            "settled_at": _stamp(item.settled_at) if item.settled_at else None,
        }

    async def compaction_preview(self) -> dict[str, Any] | None:
        """What a manual compaction would replace, or None when there is nothing."""
        session = self._require_session()
        preview = await session.compaction_preview()
        return _preview_view(preview)

    async def compact(self, instructions: str | None = None) -> dict[str, Any]:
        """Summarize the older turns now and show the new snapshot."""
        session = self._require_session()
        await self._require_model_key(session)
        result = await session.compact(instructions=instructions or None)
        return {
            "result": {
                "entry_id": result.entry_id,
                "tokens_before": result.tokens_before,
                "tokens_after": result.tokens_after,
            },
            "state": await self.state(),
        }

    async def branch_preview(self, entry_id: str) -> dict[str, Any]:
        """The branch a fork would leave behind, and whether it can be summarized."""
        session = self._require_session()
        current = await self._runtime.store.path(session.id)
        try:
            target = await self._runtime.store.get_entry(session.id, entry_id)
        except UnknownEntry as exc:
            raise ValueError(str(exc)) from exc
        target_path = await self._runtime.store.path(session.id, up_to=entry_id)
        branch = collect_branch_entries(current, target_path)
        entries = branch.entries
        rows = entry_rows(entries[-BRANCH_PREVIEW_ENTRIES:], cwd=session.cwd)
        branchable = is_branch_point(target)
        return {
            "entry_id": entry_id,
            "branchable": branchable,
            "at_head": bool(current) and current[-1].id == entry_id,
            "count": len(entries),
            "hidden": max(0, len(entries) - BRANCH_PREVIEW_ENTRIES),
            "tokens": _entries_tokens(entries),
            "can_summarize": branchable and bool(entries),
            "entries": rows,
        }

    async def switch_branch(
        self,
        entry_id: str,
        summarize: bool = False,
        instructions: str | None = None,
    ) -> dict[str, Any]:
        """Fork below a finished answer; the next question comes from the composer."""
        session = self._require_session()
        result = await session.switch_branch(
            from_entry_id=entry_id,
            summarize=bool(summarize),
            summary_instructions=instructions or None,
        )
        return {
            "summary_entry_id": result.summary_entry_id,
            "summary_error": result.summary_error,
            "state": await self.state(),
        }

    async def set_model(self, model: str) -> dict[str, Any]:
        """Use another model from the next request on."""
        session = self._require_session()
        if not self._runtime.model_available(model):
            raise ValueError(f"模型 {model} 还没有配置 API Key，请先在设置里填写")
        await session.set_model(model)
        return await self.state()

    async def set_thinking_level(self, level: str) -> dict[str, Any]:
        """Use another reasoning level from the next request on."""
        session = self._require_session()
        await session.set_thinking_level(level)  # type: ignore[arg-type]
        return await self.state()

    def drain_events(self, limit: int = 2000) -> list[dict[str, Any]]:
        """Take the queued run events for the page to apply."""
        take = max(0, int(limit))
        with self._events_lock:
            batch: list[dict[str, Any]] = []
            while self._events and len(batch) < take:
                batch.append(self._events.popleft())
        return batch

    async def close(self) -> None:
        """Detach from the session and close every file the runtime holds."""
        self._detach()
        await self._runtime.close()

    def _use(self, session: AgentSession) -> None:
        if self._session is session:
            return
        self._detach()
        self._session = session
        self._unsubscribe_agent = session.subscribe(self._agent_forward(session.id))
        self._unsubscribe_compaction = session.subscribe_compaction(
            self._compaction_forward(session.id)
        )

    def _detach(self) -> None:
        if self._unsubscribe_agent is not None:
            self._unsubscribe_agent()
        if self._unsubscribe_compaction is not None:
            self._unsubscribe_compaction()
        self._unsubscribe_agent = None
        self._unsubscribe_compaction = None
        self._session = None

    def _agent_forward(self, session_id: str) -> Any:
        async def forward(event: AgentEvent) -> None:
            self._emit(
                {
                    "type": event.type,
                    "session_id": session_id,
                    "event": event.model_dump(mode="json"),
                }
            )

        return forward

    def _compaction_forward(self, session_id: str) -> Any:
        def forward(notice: CompactionNotice) -> None:
            self._emit(
                {
                    "type": f"compaction_{notice.phase}",
                    "session_id": session_id,
                    "notice": asdict(notice),
                }
            )

        return forward

    def _emit(self, payload: dict[str, Any]) -> None:
        with self._events_lock:
            self._sequence += 1
            payload["seq"] = self._sequence
            self._events.append(payload)
            while len(self._events) > EVENT_QUEUE_LIMIT:
                self._events.popleft()

    async def _require_model_key(self, session: AgentSession) -> None:
        stats = await session.context_stats()
        if not self._runtime.model_available(stats.model):
            raise ValueError(f"模型 {stats.model} 还没有配置 API Key，请先打开设置填写")

    def _models(self) -> list[dict[str, Any]]:
        return [
            {
                "model": option.model,
                "provider": option.model.partition("/")[0],
                "model_id": option.model.partition("/")[2],
                "accepts_images": option.info.accepts_images,
                "available": option.available,
            }
            for option in self._runtime.model_options
        ]

    def _record_view(self, record: SessionRecord) -> dict[str, Any]:
        return {
            "id": record.id,
            "agent": record.agent,
            "cwd": record.cwd,
            "title": session_title(record.name, record.first_user_text),
            "created_at": _stamp(record.created_at),
            "updated_at": _stamp(record.updated_at),
        }

    def _require_session(self) -> AgentSession:
        if self._session is None:
            raise ValueError("还没有打开会话")
        return self._session


def _existing_workspace(path: str) -> Path:
    """A checked absolute directory, kept as written so an old session is found."""
    if not path or not path.strip():
        raise ValueError("工作区路径不能为空")
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise ValueError("工作区必须是绝对路径")
    if not candidate.is_dir():
        raise ValueError(f"工作区不是目录: {candidate}")
    return candidate


def _workspace(path: str) -> Path:
    """The canonical directory a user picked, resolved once on the way in."""
    return _existing_workspace(path).resolve()


def _images(values: Sequence[dict[str, Any]] | None) -> list[ImageContent]:
    if not values:
        return []
    return [ImageContent.model_validate(value) for value in values]


def _skill_view(skill: Skill) -> dict[str, Any]:
    return {
        "name": skill.name,
        "description": skill.description,
        "model_invocable": not skill.disable_model_invocation,
        "path": str(skill.file_path),
    }


def _stamp(moment: Any) -> str:
    return moment.isoformat()


def _context_view(stats: ContextStats) -> dict[str, Any]:
    percent = None
    if stats.window:
        percent = stats.tokens / stats.window
    return {
        "tokens": stats.tokens,
        "window": stats.window,
        "reserve_tokens": stats.reserve_tokens,
        "percent": percent,
        "usage": stats.usage.model_dump(mode="json"),
        "cache_hit_rate": stats.usage.cache_hit_rate,
    }


def _run_view(result: RunResult) -> dict[str, Any]:
    return {
        "agent": result.agent,
        "session_id": result.session_id,
        "run_id": result.run_id,
        "output": result.output,
        "steps": result.steps,
        "usage": result.usage.model_dump(mode="json"),
        "stop_reason": result.stop_reason,
        "duration_ms": result.duration_ms,
        "error_message": result.error_message,
    }


def _preview_view(preview: CompactionPreview | None) -> dict[str, Any] | None:
    if preview is None:
        return None
    return {
        "messages": preview.messages,
        "tokens_before": preview.tokens_before,
        "keep_recent_tokens": preview.keep_recent_tokens,
    }


def _entries_tokens(entries: Sequence[Entry]) -> int:
    total = 0
    for entry in entries:
        message = entry_message(entry)
        if message is not None:
            total += estimate_message_tokens(message)
    return total


__all__ = ["UiService"]
