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


def test_the_page_can_save_provider_keys_through_the_bridge() -> None:
    bridge = (ASSETS / "bridge.js").read_text(encoding="utf-8")
    app = (ASSETS / "app.js").read_text(encoding="utf-8")

    assert "save_api_key" in bridge
    assert "saveApiKey" in bridge
    assert "provider-keys.json" in app
    assert "openSettings" in app
