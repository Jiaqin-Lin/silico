"""Dependency rules, enforced against the real import graph.

The tests read imports from the source, so a move that forgets to update a
module is caught even when no test happens to import the moved module.
"""

from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"


def _module_name(path: Path) -> str:
    parts = path.relative_to(APP.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(path: Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    package = _module_name(path)
    found: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                base = package.split(".")
                if path.name != "__init__.py":
                    base = base[:-1]
                base = base[: len(base) - node.level + 1]
                module = ".".join([*base, module]) if module else ".".join(base)
            found.add(module)
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


def _app_modules(directory: Path) -> list[Path]:
    return sorted(
        path for path in directory.rglob("*.py") if "__pycache__" not in path.parts
    )


def _forbidden(directory: Path, prefixes: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    for path in _app_modules(directory):
        for module in _imports(path):
            matches = any(
                module == prefix or module.startswith(f"{prefix}.")
                for prefix in prefixes
            )
            if matches:
                violations.append(f"{path.relative_to(APP)} imports {module}")
    return violations


def test_core_does_not_know_outer_layers() -> None:
    assert _forbidden(APP / "core", ("app.agent", "app.store", "app.llm")) == []


def test_store_does_not_know_the_agent() -> None:
    assert _forbidden(APP / "store", ("app.agent",)) == []


def test_agent_depends_on_the_stream_protocol_not_litellm() -> None:
    assert _forbidden(APP / "agent", ("app.llm.litellm",)) == []


def test_ui_reads_sessions_through_the_service() -> None:
    assert _forbidden(APP / "ui", ("app.store.session_file", "app.llm.litellm")) == []


def test_settings_is_the_bottom_layer() -> None:
    path = APP / "settings.py"
    assert not [module for module in _imports(path) if module.startswith("app.")]


def test_no_module_still_lives_under_app_infra() -> None:
    assert _forbidden(APP, ("app.infra",)) == []
    assert not (APP / "infra").exists()
