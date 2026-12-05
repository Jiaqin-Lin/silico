"""The pywebview adapter: synchronous calls in, JSON envelopes out.

pywebview runs JS API methods on worker threads. The service owns one asyncio
loop on its own thread, so this class only marshals. The page polls
`drain_events` instead of having Python call into the webview from a thread.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import shutil
import subprocess
import tempfile
import threading
import webbrowser
from collections.abc import Awaitable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.bootstrap import Runtime, build_runtime
from app.ui.service import UiService

_SAFE_URL_SCHEMES = {"http", "https", "mailto"}


class DesktopApi:
    """The object pywebview exposes as `window.pywebview.api`."""

    def __init__(self, *, sessions_dir: str | Path | None = None) -> None:
        self._sessions_dir = sessions_dir
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="silico-ui", daemon=True
        )
        self._thread.start()
        self._runtime: Runtime | None = None
        self._service: UiService | None = None
        self._window: Any | None = None
        self._closed = False

    def bootstrap(self) -> dict[str, Any]:
        """Agents, models, and thinking levels for the first screen."""
        return self._envelope("bootstrap")

    def list_sessions(self, cwd: str, agent: str | None = None) -> dict[str, Any]:
        """This workspace's sessions, optionally narrowed to one agent."""
        return self._envelope("list_sessions", cwd, agent)

    def list_projects(self, agent: str) -> dict[str, Any]:
        """Every workspace with sessions for this agent, grouped by workspace."""
        return self._envelope("list_projects", agent)

    def workspace(self, path: str) -> dict[str, Any]:
        """Validate a typed workspace path."""
        return self._envelope("workspace", path)

    def create_session(self, agent_id: str, cwd: str) -> dict[str, Any]:
        """Start a session and return its first snapshot."""
        return self._envelope("create_session", agent_id, cwd)

    def open_session(self, cwd: str, session_id: str) -> dict[str, Any]:
        """Open an existing session and return its snapshot."""
        return self._envelope("open_session", cwd, session_id)

    def state(self) -> dict[str, Any]:
        """Refresh the current conversation."""
        return self._envelope("state")

    def say(
        self,
        text: str,
        skill: str | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Answer one message."""
        return self._envelope("say", text, skill, images)

    def steer(
        self, text: str, images: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Queue a steering message for the running turn."""
        return self._envelope("steer", text, images)

    def follow_up(
        self, text: str, images: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Queue a follow-up message for when the run would stop."""
        return self._envelope("follow_up", text, images)

    def input_state(self, input_id: str) -> dict[str, Any]:
        """What became of one queued message."""
        return self._envelope("input_state", input_id)

    def compaction_preview(self) -> dict[str, Any]:
        """What a manual compaction would replace."""
        return self._envelope("compaction_preview")

    def compact(self, instructions: str | None = None) -> dict[str, Any]:
        """Summarize the older turns now."""
        return self._envelope("compact", instructions)

    def branch_preview(self, entry_id: str) -> dict[str, Any]:
        """The abandoned branch a fork would summarize."""
        return self._envelope("branch_preview", entry_id)

    def switch_branch(
        self,
        entry_id: str,
        summarize: bool = False,
        instructions: str | None = None,
    ) -> dict[str, Any]:
        """Fork below an answer; the next question comes from the composer."""
        return self._envelope("switch_branch", entry_id, summarize, instructions)

    def set_model(self, model: str) -> dict[str, Any]:
        """Use another model from the next request on."""
        return self._envelope("set_model", model)

    def set_thinking_level(self, level: str) -> dict[str, Any]:
        """Use another reasoning level from the next request on."""
        return self._envelope("set_thinking_level", level)

    def save_api_key(self, provider: str, key: str) -> dict[str, Any]:
        """Save one provider API key locally and refresh model availability."""
        return self._envelope("save_api_key", provider, key)

    def drain_events(self) -> list[dict[str, Any]]:
        """Take queued run events; the page polls this several times a second."""
        if self._service is None:
            return []
        return self._service.drain_events()

    def choose_workspace(self, default_path: str | None = None) -> dict[str, Any]:
        """Open the native folder picker and return the chosen directory."""
        try:
            import webview

            if self._window is None:
                raise RuntimeError("窗口还没有准备好")
            chosen = self._window.create_file_dialog(
                webview.FileDialog.FOLDER,
                directory=default_path or str(Path.home()),
            )
            return {"ok": True, "data": chosen[0] if chosen else None}
        except Exception as exc:  # noqa: BLE001 - reported to the page
            return _failure(exc)

    def open_external(self, url: str) -> dict[str, Any]:
        """Open an http(s) or mailto link in the system browser."""
        try:
            scheme = urlparse(url).scheme.lower()
            if scheme not in _SAFE_URL_SCHEMES:
                raise ValueError(f"拒绝打开这个链接: {url}")
            webbrowser.open(url)
            return {"ok": True, "data": None}
        except Exception as exc:  # noqa: BLE001 - reported to the page
            return _failure(exc)

    def copy_text(self, text: str) -> dict[str, Any]:
        """Put text on the system clipboard when the webview API is unavailable."""
        try:
            _copy_text(text)
            return {"ok": True, "data": None}
        except Exception as exc:  # noqa: BLE001 - reported to the page
            return _failure(exc)

    def copy_image(self, mime_type: str, data: str) -> dict[str, Any]:
        """Put a base64 image on the system clipboard as PNG."""
        try:
            _copy_image(mime_type, data)
            return {"ok": True, "data": None}
        except Exception as exc:  # noqa: BLE001 - reported to the page
            return _failure(exc)

    def shutdown(self) -> None:
        """Close the runtime and stop the service loop; called after the window."""
        if self._closed:
            return
        self._closed = True
        if self._service is not None:
            with contextlib.suppress(Exception):
                self._call(self._service.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        if not self._loop.is_running():
            self._loop.close()

    def _attach_window(self, window: Any) -> None:
        self._window = window

    def _envelope(self, name: str, *args: Any) -> dict[str, Any]:
        if self._closed:
            return {"ok": False, "error": "窗口已经关闭", "kind": "Closed"}
        try:
            return {"ok": True, "data": self._call(self._invoke(name, *args))}
        except Exception as exc:  # noqa: BLE001 - the page shows the message
            return _failure(exc)

    async def _invoke(self, name: str, *args: Any) -> Any:
        if self._service is None:
            self._runtime = await build_runtime(sessions_dir=self._sessions_dir)
            self._service = UiService(self._runtime)
        return await getattr(self._service, name)(*args)

    def _call(self, coroutine: Awaitable[Any]) -> Any:
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result()


def _failure(exc: Exception) -> dict[str, Any]:
    return {
        "ok": False,
        "error": str(exc) or type(exc).__name__,
        "kind": type(exc).__name__,
    }


def _copy_text(text: str) -> None:
    if shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=5)
        return
    if shutil.which("wl-copy"):
        subprocess.run(["wl-copy"], input=text.encode("utf-8"), check=True, timeout=5)
        return
    if shutil.which("xclip"):
        subprocess.run(
            ["xclip", "-selection", "clipboard"],
            input=text.encode("utf-8"),
            check=True,
            timeout=5,
        )
        return
    raise ValueError("当前系统没有可用的剪贴板命令")


def _copy_image(mime_type: str, data: str) -> None:
    """Convert any accepted image to PNG and hand it to the macOS pasteboard."""
    if not mime_type.startswith("image/"):
        raise ValueError(f"不是图片类型: {mime_type}")
    if not shutil.which("osascript"):
        raise ValueError("当前系统不支持从界面复制图片")
    from io import BytesIO

    from PIL import Image

    raw = base64.b64decode(data, validate=True)
    with Image.open(BytesIO(raw)) as image:
        converted = image.convert("RGBA" if image.mode == "RGBA" else "RGB")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
            path = handle.name
        try:
            converted.save(path, format="PNG")
            script = (
                'set the clipboard to (read (POSIX file "'
                + path.replace('"', '\\"')
                + '") as «class PNGf»)'
            )
            subprocess.run(["osascript", "-e", script], check=True, timeout=10)
        finally:
            Path(path).unlink(missing_ok=True)


__all__ = ["DesktopApi"]
