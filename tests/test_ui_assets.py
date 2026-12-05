"""The desktop page is shipped as files, so the shell and its contract stay local."""

from __future__ import annotations

from app.ui import UiService
from app.ui.bridge import DesktopApi
from app.ui.desktop import ASSETS


def test_the_desktop_page_references_every_asset_it_needs() -> None:
    index = (ASSETS / "index.html").read_text(encoding="utf-8")

    for name in ("app.css", "util.js", "bridge.js", "app.js"):
        assert f'"{name}"' in index
        assert (ASSETS / name).is_file()
    order = [index.index(f'"{name}"') for name in ("util.js", "bridge.js", "app.js")]
    assert order == sorted(order)


def test_the_page_policy_allows_pywebview_but_no_inline_scripts() -> None:
    """pywebview creates its JS API with `new Function`; keep inline scripts off."""
    index = (ASSETS / "index.html").read_text(encoding="utf-8")

    assert "script-src 'self' 'unsafe-eval'" in index
    assert "script-src 'self' 'unsafe-inline'" not in index
    assert "script-src 'self' 'unsafe-eval' 'unsafe-inline'" not in index


def test_the_ui_package_exports_the_service() -> None:
    assert UiService.__name__ == "UiService"


def test_closed_desktop_api_reports_a_typed_failure() -> None:
    api = DesktopApi()
    api.shutdown()

    result = api.state()

    assert result == {"ok": False, "error": "窗口已经关闭", "kind": "Closed"}


def test_copy_image_rejects_a_non_image_type_without_touching_the_pasteboard() -> None:
    api = DesktopApi()
    try:
        result = api.copy_image("text/plain", "aGVsbG8=")
    finally:
        api.shutdown()

    assert result["ok"] is False
    assert result["kind"] == "ValueError"
    assert "不是图片类型" in result["error"]


def test_the_settings_page_is_reachable_from_the_picker_and_the_chat() -> None:
    index = (ASSETS / "index.html").read_text(encoding="utf-8")

    assert 'id="settings-fab"' in index
    assert 'id="chat-settings"' in index
    assert 'id="key-banner"' in index


def test_the_picker_enters_the_chat_with_sessions_grouped_by_project() -> None:
    index = (ASSETS / "index.html").read_text(encoding="utf-8")
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    assert 'id="workspace-screen"' not in index
    assert 'id="project-list"' in index
    assert 'id="add-workspace"' in index
    assert 'id="empty-add-workspace"' in index
    assert "添加工作目录" in index
    assert "listProjects" in app
    assert "openAddWorkspace" in app
    assert "project-group" in app


def test_the_page_lists_projects_through_the_bridge() -> None:
    bridge = (ASSETS / "bridge.js").read_text(encoding="utf-8")
    api = (ASSETS.parent / "bridge.py").read_text(encoding="utf-8")

    assert "list_projects" in api
    assert "listProjects" in bridge


def test_the_page_can_save_provider_keys_through_the_bridge() -> None:
    bridge = (ASSETS / "bridge.js").read_text(encoding="utf-8")
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    assert "save_api_key" in bridge
    assert "saveApiKey" in bridge
    assert "provider-keys.json" in app
    assert "openSettings" in app


def test_the_page_shows_the_cache_hit_rate_from_the_snapshot() -> None:
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    assert "cache_hit_rate" in app
    assert "缓存命中" in app


def test_choosing_another_agent_clears_the_previous_transcript() -> None:
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    start = app.index("function clearAgentDependent()")
    end = app.index("async function restoreAgent()")
    scope = app[start:end]

    assert "state.snapshot = null" in scope
    assert "renderMessages()" in scope


def test_the_skill_button_is_the_only_way_to_select_a_skill() -> None:
    index = (ASSETS / "index.html").read_text(encoding="utf-8")
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    assert "/skill:" not in index
    assert "/skill:" not in app


def test_a_branch_switch_does_not_ask_for_the_first_message() -> None:
    bridge_js = (ASSETS / "bridge.js").read_text(encoding="utf-8")
    bridge_py = (ASSETS.parent / "bridge.py").read_text(encoding="utf-8")
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    assert "switchBranch" in bridge_js
    assert "switch_branch" in bridge_py
    assert "新分支的第一句话" not in app
