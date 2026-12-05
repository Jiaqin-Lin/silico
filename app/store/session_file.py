"""A session as one append-only JSONL file, with a lock held while it is open.

The file is the whole record: a header line says which session and directory it
belongs to, every later line is one entry. Nothing is rewritten, and a failed
append is truncated back to where it started so the next line is still a line.

Locking is per session file, not per directory. A second opener -- another
window, another process -- fails at `flock` instead of writing a second writer's
lines into the same transcript.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, get_args

from pydantic import TypeAdapter, ValidationError

from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.llm import THINKING_LEVELS
from app.core.messages import Message, UserMessage, content_text

from .session import (
    BranchSummaryEntry,
    CompactionEntry,
    CompactionReason,
    ContextEditEntry,
    Entry,
    EntryConflict,
    MessageEntry,
    ModelChangeEntry,
    SessionHeader,
    SessionInfoEntry,
    SessionRecord,
    ThinkingLevelChangeEntry,
    UnknownEntry,
    UnknownSession,
    entry_payload,
    same_entry,
)

logger = logging.getLogger(__name__)

CWD_SLUG_LIMIT = 180
CWD_SLUG_KEEP = 80

_MESSAGE = TypeAdapter(Message)
_HELD_PATHS: set[str] = set()


class FileSessionError(Exception):
    pass


class SessionLocked(FileSessionError):
    """Another opener already holds this session file."""


class BrokenSession(FileSessionError):
    """The file is missing the header or the header is not valid."""


class IncompatibleSession(FileSessionError):
    """The file was written by a newer format version."""


class SessionWriteError(FileSessionError):
    """An append did not reach the file; it was rolled back."""


@dataclass(slots=True)
class _OpenSession:
    header: SessionHeader
    record: SessionRecord
    path: Path | None
    file: IO[bytes] | None
    entries: dict[str, Entry]
    leaf_id: str | None
    offset: int
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class FileSessionStore:
    """The session store backed by `~/.silico/sessions`-style files."""

    def __init__(
        self,
        root: Path,
        *,
        clock: Clock = SYSTEM_CLOCK,
        ids: IdSource = DEFAULT_IDS,
    ) -> None:
        self._root = Path(root)
        self._clock = clock
        self._ids = ids
        self._open: dict[str, _OpenSession] = {}

    async def create(self, *, agent: str, cwd: str) -> SessionRecord:
        """Register a session in memory; its file appears on the first append."""
        if not Path(cwd).is_absolute():
            raise ValueError("cwd must be an absolute path")
        moment = self._clock.now()
        identifier = self._ids.new_id()
        header = SessionHeader(id=identifier, timestamp=moment, cwd=cwd, agent=agent)
        record = SessionRecord(
            id=identifier,
            agent=agent,
            cwd=cwd,
            created_at=moment,
            updated_at=moment,
        )
        self._open[identifier] = _OpenSession(
            header=header,
            record=record,
            path=None,
            file=None,
            entries={},
            leaf_id=None,
            offset=0,
        )
        return record

    async def find(self, *, cwd: str, session_id: str) -> SessionRecord | None:
        """Open the session with this id in `cwd`'s directory, if it exists."""
        opened = self._open.get(session_id)
        if opened is not None and opened.path is not None and opened.record.cwd == cwd:
            return opened.record
        found = await asyncio.to_thread(self._find_path, cwd, session_id)
        if found is None:
            return None
        session = await asyncio.to_thread(self._load, found)
        self._open[session_id] = session
        return session.record

    async def append(self, session_id: str, entries: Sequence[Entry]) -> list[Entry]:
        """Append entries under the current leaf; the store fills link and time."""
        if not entries:
            return []
        if len({entry.id for entry in entries}) != len(entries):
            raise ValueError("entry ids must be unique within one append")
        session = self._require(session_id)
        async with session.lock:
            candidates = self._chain(session, entries)
            if not candidates:
                return []
            written = await asyncio.to_thread(
                self._append_blocking, session, candidates
            )
            self._record_append(session, written)
            return written

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        """The entries from the root to the leaf (or to `up_to`), oldest first."""
        session = self._require(session_id)
        async with session.lock:
            cursor = session.leaf_id if up_to is None else up_to
            if cursor is not None and cursor not in session.entries:
                raise UnknownEntry(f"entry {cursor} is not in session {session_id}")
            return self._walk(session, cursor)

    async def leaf(self, session_id: str) -> str | None:
        """The entry new appends will hang from."""
        session = self._require(session_id)
        async with session.lock:
            return session.leaf_id

    async def set_leaf(self, session_id: str, entry_id: str | None) -> None:
        """Move the leaf; a branch switch writes no message entry."""
        session = self._require(session_id)
        async with session.lock:
            if entry_id is not None and entry_id not in session.entries:
                raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
            session.leaf_id = entry_id
            session.record = replace(
                session.record,
                name=_latest_name(session.entries, entry_id),
                first_user_text=_first_user_text(session.entries, entry_id),
            )

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        """One entry by id; unknown ids are an error, not None."""
        session = self._require(session_id)
        entry = session.entries.get(entry_id)
        if entry is None:
            raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
        return entry

    async def list(
        self, *, cwd: str, agent: str | None = None, limit: int = 50
    ) -> list[SessionRecord]:
        """This directory's sessions, newest file first, with their latest names."""
        if limit <= 0:
            raise ValueError("limit must be positive")
        directory = self._directory(cwd)
        records = await asyncio.to_thread(self._list_blocking, directory, agent)
        records.sort(key=lambda record: (record.updated_at, record.id), reverse=True)
        return records[:limit]

    async def workspaces(self, *, agent: str | None = None) -> list[str]:
        """Every workspace with a session file, narrowed to one agent."""
        return await asyncio.to_thread(self._workspaces_blocking, agent)

    async def delete(self, *, cwd: str, session_id: str) -> None:
        """Delete the file after closing our handle; refuse one another opener holds."""
        session = self._open.get(session_id)
        if session is not None and session.record.cwd != cwd:
            session = None
        if session is not None and session.path is not None:
            await asyncio.to_thread(self._delete_path, session.path, session)
            self._open.pop(session_id, None)
            return
        found = await asyncio.to_thread(self._find_path, cwd, session_id)
        if found is None:
            self._open.pop(session_id, None)
            return
        await asyncio.to_thread(self._delete_path, found, None)
        self._open.pop(session_id, None)

    async def close(self) -> None:
        """Release every open file handle and the locks they hold."""
        for session in list(self._open.values()):
            await asyncio.to_thread(self._close_handle, session)
        self._open.clear()

    def _require(self, session_id: str) -> _OpenSession:
        session = self._open.get(session_id)
        if session is None:
            raise UnknownSession(f"no session with id {session_id}")
        return session

    def _directory(self, cwd: str) -> Path:
        return self._root / encode_cwd(cwd)

    def _find_path(self, cwd: str, session_id: str) -> Path | None:
        directory = self._directory(cwd)
        if not directory.is_dir():
            return None
        for path in sorted(directory.glob("*.jsonl")):
            try:
                header = _read_header(path)
            except FileSessionError:
                if path.name.endswith(f"_{session_id}.jsonl"):
                    raise
                logger.warning("skipping unreadable session file %s", path)
                continue
            if header is None:
                if path.name.endswith(f"_{session_id}.jsonl"):
                    raise BrokenSession(f"{path} does not start with a header")
                continue
            if header.id == session_id:
                return path
        return None

    def _load(self, path: Path) -> _OpenSession:
        key = str(path.resolve())
        if key in _HELD_PATHS:
            raise SessionLocked(f"session file {path} is already open")
        file = open(path, "r+b")  # noqa: SIM115 - the handle lives until close()
        try:
            _lock(file, path)
        except Exception:
            file.close()
            raise

        try:
            data = file.read()
            lines = data.split(b"\n")
            if not lines or not lines[0].strip():
                raise BrokenSession(f"{path} does not start with a session header")
            header = _header_from_bytes(lines[0], path)
            entries, leaf_id, warnings = _entries_from_lines(lines[1:], path)
            for warning in warnings:
                logger.warning("%s: %s", path, warning)
            offset = len(data)
            if data and not data.endswith(b"\n"):
                file.seek(0, os.SEEK_END)
                file.write(b"\n")
                file.flush()
                os.fsync(file.fileno())
                offset += 1
            file.seek(offset)
        except Exception:
            _unlock(file)
            file.close()
            raise

        _HELD_PATHS.add(key)
        session = _OpenSession(
            header=header,
            record=_record_from(header, path, entries, leaf_id),
            path=path,
            file=file,
            entries=entries,
            leaf_id=leaf_id,
            offset=offset,
        )
        _warn_about_edits(header, entries, leaf_id)
        return session

    def _chain(self, session: _OpenSession, entries: Sequence[Entry]) -> list[Entry]:
        parent = session.leaf_id
        candidates: list[Entry] = []
        for entry in entries:
            existing = session.entries.get(entry.id)
            if existing is not None:
                if not same_entry(existing, entry):
                    raise EntryConflict(
                        f"entry {entry.id} already exists with different content"
                    )
                parent = existing.id
                continue
            if isinstance(entry, ContextEditEntry) and entry.replacement is not None:
                raise ValueError("context_edit only supports replacement: null")
            candidate = replace(entry, parent_id=parent, timestamp=self._clock.now())
            candidates.append(candidate)
            parent = candidate.id
        return candidates

    def _append_blocking(
        self, session: _OpenSession, entries: list[Entry]
    ) -> list[Entry]:
        file = session.file
        created = file is None
        offset = 0
        try:
            if file is None:
                file = self._create_file(session)
                offset = file.tell()
            else:
                offset = session.offset
                file.seek(offset)
            for entry in entries:
                file.write(_entry_line(entry))
            file.flush()
            os.fsync(file.fileno())
        except Exception as exc:
            if file is not None:
                _truncate(file, offset)
                if created:
                    path = session.path
                    _release_path(file, path)
                    file.close()
                    session.file = None
                    session.path = None
                    if path is not None:
                        path.unlink(missing_ok=True)
            raise SessionWriteError(f"could not append to session: {exc}") from exc
        return entries

    def _create_file(self, session: _OpenSession) -> IO[bytes]:
        directory = self._directory(session.header.cwd)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / _file_name(session.header)
        key = str(path.resolve())
        if key in _HELD_PATHS:
            raise SessionLocked(f"session file {path} is already open")
        file = open(path, "xb")  # noqa: SIM115 - kept for later appends
        try:
            _lock(file, path)
        except Exception:
            file.close()
            path.unlink(missing_ok=True)
            raise
        _HELD_PATHS.add(key)
        session.file = file
        session.path = path
        file.write(_header_line(session.header))
        return file

    def _record_append(self, session: _OpenSession, entries: list[Entry]) -> None:
        for entry in entries:
            session.entries[entry.id] = entry
        session.leaf_id = entries[-1].id
        session.offset = session.file.tell() if session.file is not None else 0
        # The name belongs to the path, and a new entry may be on a branch the
        # tree just moved to; carrying the old record's name would be stale.
        session.record = replace(
            session.record,
            name=_latest_name(session.entries, session.leaf_id),
            first_user_text=_first_user_text(session.entries, session.leaf_id),
            updated_at=entries[-1].timestamp,
        )

    def _walk(self, session: _OpenSession, cursor: str | None) -> list[Entry]:
        path: list[Entry] = []
        seen: set[str] = set()
        while cursor is not None:
            entry = session.entries.get(cursor)
            if entry is None:
                logger.warning(
                    "session %s: parent %s is missing; history starts after it",
                    session.header.id,
                    cursor,
                )
                break
            if entry.id in seen:
                logger.warning(
                    "session %s: entry %s is its own ancestor",
                    session.header.id,
                    entry.id,
                )
                break
            seen.add(entry.id)
            path.append(entry)
            cursor = entry.parent_id
        path.reverse()
        return path

    def _workspaces_blocking(self, agent: str | None) -> list[str]:
        if not self._root.is_dir():
            return []
        found: set[str] = set()
        for directory in sorted(self._root.iterdir()):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.jsonl")):
                try:
                    header = _read_header(path)
                except FileSessionError:
                    logger.warning("skipping unreadable session file %s", path)
                    continue
                if header is None:
                    continue
                if agent is None or header.agent == agent:
                    # One file is enough to know this directory's workspace.
                    found.add(header.cwd)
                    break
        return sorted(found)

    def _list_blocking(self, directory: Path, agent: str | None) -> list[SessionRecord]:
        if not directory.is_dir():
            return []
        records: list[SessionRecord] = []
        for path in sorted(directory.glob("*.jsonl")):
            try:
                data = path.read_bytes()
                lines = data.split(b"\n")
                if not lines or not lines[0].strip():
                    continue
                header = _header_from_bytes(lines[0], path)
                # The header already says whose session this is, so a narrowed
                # listing never pays to read the entries of another agent's file.
                if agent is not None and header.agent != agent:
                    continue
                entries, leaf_id, _ = _entries_from_lines(lines[1:], path)
                records.append(_record_from(header, path, entries, leaf_id))
            except (OSError, ValueError, FileSessionError):
                logger.warning("skipping unreadable session file %s", path)
        return records

    def _delete_path(self, path: Path, session: _OpenSession | None) -> None:
        key = str(path.resolve())
        if session is not None:
            self._close_handle(session)
            _HELD_PATHS.discard(key)
            path.unlink(missing_ok=True)
            return
        if key in _HELD_PATHS:
            raise SessionLocked(f"session file {path} is in use")
        with open(path, "rb") as file:
            try:
                _lock(file, path)
            except SessionLocked:
                raise
            finally:
                _unlock(file)
        path.unlink(missing_ok=True)

    def _close_handle(self, session: _OpenSession) -> None:
        if session.file is None:
            return
        _unlock(session.file)
        session.file.close()
        if session.path is not None:
            _HELD_PATHS.discard(str(session.path.resolve()))
        session.file = None


def encode_cwd(cwd: str) -> str:
    """The directory name a workspace's sessions live under."""
    if cwd == "/":
        return "--root--"
    slug = cwd.lstrip("/").replace("/", "-").replace("\\", "-").replace(":", "-")
    if len(slug.encode("utf-8")) > CWD_SLUG_LIMIT:
        digest = hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:8]
        slug = f"{_truncate_bytes(slug, CWD_SLUG_KEEP)}-{digest}"
    return f"--{slug}--"


def _truncate_bytes(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _file_name(header: SessionHeader) -> str:
    moment = header.timestamp.astimezone(UTC)
    stamp = moment.strftime("%Y%m%dT%H%M%S") + f"{moment.microsecond // 1000:03d}Z"
    return f"{stamp}_{header.id}.jsonl"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_stamp(value: Any, path: Path) -> datetime:
    if not isinstance(value, str):
        raise BrokenSession(f"{path} has an entry without a timestamp")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BrokenSession(f"{path} has an unreadable timestamp {value!r}") from exc
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _header_line(header: SessionHeader) -> bytes:
    record = {
        "type": "session",
        "version": header.version,
        "id": header.id,
        "timestamp": _stamp(header.timestamp),
        "cwd": header.cwd,
        "agent": header.agent,
    }
    return (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")


def _header_from_bytes(line: bytes, path: Path) -> SessionHeader:
    try:
        record = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokenSession(f"{path} does not start with a JSON header") from exc
    if not isinstance(record, dict) or record.get("type") != "session":
        raise BrokenSession(f"{path} does not start with a session header")
    version = record.get("version")
    if not isinstance(version, int):
        raise BrokenSession(f"{path} header has no version")
    if version > 3:
        raise IncompatibleSession(
            f"{path} uses session format {version}; this program reads versions "
            "1, 2 and 3"
        )
    if version not in (1, 2, 3):
        raise BrokenSession(f"{path} header has an unknown version {version!r}")
    identifier = record.get("id")
    cwd = record.get("cwd")
    agent = record.get("agent")
    if not all(isinstance(value, str) and value for value in (identifier, cwd, agent)):
        raise BrokenSession(f"{path} header is missing id, cwd, or agent")
    if not Path(cwd).is_absolute():
        raise BrokenSession(f"{path} header cwd is not an absolute path")
    return SessionHeader(
        id=identifier,
        timestamp=_parse_stamp(record.get("timestamp"), path),
        cwd=cwd,
        agent=agent,
        version=version,
    )


def _read_header(path: Path) -> SessionHeader | None:
    try:
        with open(path, "rb") as file:
            line = file.readline()
    except OSError as exc:
        raise BrokenSession(f"could not read {path}: {exc}") from exc
    if not line.strip():
        return None
    return _header_from_bytes(line, path)


def _entry_line(entry: Entry) -> bytes:
    record: dict[str, Any] = {
        "type": entry.type,
        "id": entry.id,
        "parent_id": entry.parent_id,
        "timestamp": _stamp(entry.timestamp),
        **entry_payload(entry),
    }
    return (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")


def _with_block_content(message: dict[str, Any]) -> dict[str, Any]:
    """Read old text-only content as one text block; the model has one shape."""
    if message.get("role") not in ("user", "toolResult"):
        return message
    content = message.get("content")
    if not isinstance(content, str):
        return message
    return {**message, "content": [{"type": "text", "text": content}]}


def _entry_from_record(record: dict[str, Any], path: Path) -> Entry:
    kind = record.get("type")
    identifier = record.get("id")
    parent_id = record.get("parent_id")
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("entry has no id")
    if parent_id is not None and not isinstance(parent_id, str):
        raise ValueError("entry parent_id is not a string")
    timestamp = _parse_stamp(record.get("timestamp"), path)

    if kind == "message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise ValueError("message entry has no message object")
        return MessageEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            message=_MESSAGE.validate_python(_with_block_content(message)),
        )
    if kind == "compaction":
        return CompactionEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            summary=_string(record, "summary"),
            first_kept_entry_id=_string(record, "first_kept_entry_id"),
            tokens_before=_integer(record, "tokens_before"),
            tokens_after=_optional_integer(record, "tokens_after"),
            reason=_compaction_reason(record.get("reason")),
            read_files=_strings(record.get("read_files")),
            modified_files=_strings(record.get("modified_files")),
        )
    if kind == "branch_summary":
        from_id = record.get("from_id")
        if from_id is not None and not isinstance(from_id, str):
            raise ValueError("branch summary from_id is not a string")
        return BranchSummaryEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            summary=_string(record, "summary"),
            from_id=from_id,
            read_files=_strings(record.get("read_files")),
            modified_files=_strings(record.get("modified_files")),
        )
    if kind == "model_change":
        return ModelChangeEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            model=_string(record, "model"),
        )
    if kind == "thinking_level_change":
        level = _string(record, "level")
        if level not in THINKING_LEVELS:
            raise ValueError(f"unknown thinking level {level!r}")
        return ThinkingLevelChangeEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            level=level,
        )
    if kind == "session_info":
        return SessionInfoEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            name=_string(record, "name"),
        )
    if kind == "context_edit":
        if record.get("replacement") is not None:
            raise ValueError("context_edit only supports replacement: null")
        return ContextEditEntry(
            id=identifier,
            parent_id=parent_id,
            timestamp=timestamp,
            target_id=_string(record, "target_id"),
        )
    raise ValueError(f"unknown entry type {kind!r}")


def _string(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise ValueError(f"entry field {key!r} is not a string")
    return value


def _integer(record: dict[str, Any], key: str) -> int:
    value = record.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"entry field {key!r} is not an integer")
    return value


def _optional_integer(record: dict[str, Any], key: str) -> int | None:
    value = record.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"entry field {key!r} is not an integer")
    return value


def _compaction_reason(value: Any) -> CompactionReason | None:
    if value is None:
        return None
    if value not in get_args(CompactionReason):
        raise ValueError(f"unknown compaction reason {value!r}")
    return value


def _strings(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("file lists must be lists of strings")
    return value


def _entries_from_lines(
    lines: list[bytes], path: Path
) -> tuple[dict[str, Entry], str | None, list[str]]:
    entries: dict[str, Entry] = {}
    warnings: list[str] = []
    leaf_id: str | None = None
    for number, raw in enumerate(lines, start=2):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            warnings.append(f"line {number} is not JSON; skipping it")
            continue
        if not isinstance(record, dict):
            warnings.append(f"line {number} is not an object; skipping it")
            continue
        try:
            entry = _entry_from_record(record, path)
        except (FileSessionError, ValueError, ValidationError) as exc:
            warnings.append(f"line {number} is not a valid entry ({exc}); skipping")
            continue
        if entry.id in entries:
            warnings.append(f"line {number} repeats entry {entry.id}; skipping it")
            continue
        entries[entry.id] = entry
        leaf_id = entry.id
    return entries, leaf_id, warnings


def _warn_about_edits(
    header: SessionHeader, entries: dict[str, Entry], leaf_id: str | None
) -> None:
    path_ids: set[str] = set()
    cursor = leaf_id
    while cursor is not None:
        entry = entries.get(cursor)
        if entry is None:
            break
        path_ids.add(entry.id)
        cursor = entry.parent_id
    for entry in entries.values():
        if not isinstance(entry, ContextEditEntry):
            continue
        target = entries.get(entry.target_id)
        if not isinstance(target, MessageEntry) or target.id not in path_ids:
            logger.warning(
                "session %s: context_edit %s points outside the current path; "
                "ignoring it",
                header.id,
                entry.id,
            )


def _record_from(
    header: SessionHeader,
    path: Path,
    entries: dict[str, Entry],
    leaf_id: str | None,
) -> SessionRecord:
    name = _latest_name(entries, leaf_id)
    try:
        updated_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        updated_at = header.timestamp
    return SessionRecord(
        id=header.id,
        agent=header.agent,
        cwd=header.cwd,
        name=name,
        first_user_text=_first_user_text(entries, leaf_id),
        created_at=header.timestamp,
        updated_at=updated_at,
    )


def _first_user_text(entries: dict[str, Entry], leaf_id: str | None) -> str | None:
    """The first question on this path, for a listing that has no name yet."""
    path = _walk_ids(entries, leaf_id)
    for entry_id in path:
        entry = entries.get(entry_id)
        if isinstance(entry, MessageEntry) and isinstance(entry.message, UserMessage):
            return content_text(entry.message.content)
    return None


def _walk_ids(entries: dict[str, Entry], leaf_id: str | None) -> list[str]:
    """Entry ids from root to leaf; malformed links stop the walk."""
    path: list[str] = []
    cursor = leaf_id
    seen: set[str] = set()
    while cursor is not None and cursor not in seen:
        entry = entries.get(cursor)
        if entry is None:
            break
        seen.add(cursor)
        path.append(cursor)
        cursor = entry.parent_id
    path.reverse()
    return path


def _latest_name(entries: dict[str, Entry], leaf_id: str | None) -> str | None:
    cursor = leaf_id
    seen: set[str] = set()
    while cursor is not None and cursor not in seen:
        entry = entries.get(cursor)
        if entry is None:
            return None
        if isinstance(entry, SessionInfoEntry):
            return entry.name
        seen.add(entry.id)
        cursor = entry.parent_id
    return None


def _lock(file: IO[bytes], path: Path) -> None:
    try:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise SessionLocked(f"session file {path} is in use") from exc


def _unlock(file: IO[bytes]) -> None:
    with contextlib.suppress(OSError, ValueError):
        fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _release_path(file: IO[bytes], path: Path | None) -> None:
    _unlock(file)
    if path is not None:
        _HELD_PATHS.discard(str(path.resolve()))


def _truncate(file: IO[bytes], offset: int) -> None:
    try:
        file.seek(offset)
        file.truncate()
        file.flush()
        os.fsync(file.fileno())
    except OSError:
        logger.exception("could not truncate a failed append")


__all__ = [
    "BrokenSession",
    "FileSessionError",
    "FileSessionStore",
    "IncompatibleSession",
    "SessionLocked",
    "SessionWriteError",
    "encode_cwd",
]
