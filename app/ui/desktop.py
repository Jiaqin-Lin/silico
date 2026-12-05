"""Open the desktop window around the local UI.

The page is served by pywebview's loopback-only server so relative CSS and JS
load without a build step or a network fetch. Everything else is local: session
files, models, and assets.
"""

from __future__ import annotations

from pathlib import Path

from .bridge import DesktopApi

ASSETS = Path(__file__).resolve().parent / "assets"


def main(*, debug: bool = False) -> None:
    """Start the desktop process; the runtime is built on first use."""
    import webview

    api = DesktopApi()
    window = webview.create_window(
        "Silico",
        url=str(ASSETS / "index.html"),
        js_api=api,
        width=1440,
        height=900,
        min_size=(1040, 680),
        background_color="#08090A",
        text_select=True,
    )
    if window is None:
        raise RuntimeError("无法创建 Silico 窗口")
    api._attach_window(window)
    storage = Path.home() / ".silico" / "ui"
    storage.mkdir(parents=True, exist_ok=True)
    try:
        webview.start(
            http_server=True,
            private_mode=False,
            storage_path=str(storage),
            debug=debug,
        )
    finally:
        api.shutdown()


if __name__ == "__main__":
    main()
