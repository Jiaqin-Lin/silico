"""Provider API keys a user enters in the desktop settings.

The file lives under the user's home directory, is readable only by that user,
and never travels with the repository. A missing file means no saved keys; a
malformed one is an error instead of silently discarding credentials.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

KEY_FILE_VERSION = 1
MAX_KEY_LENGTH = 8192
DEFAULT_KEY_PATH = Path.home() / ".silico" / "provider-keys.json"


class ProviderKeyError(RuntimeError):
    """The saved provider keys cannot be read or written."""


class ProviderKeyStore:
    """One JSON file holding `provider -> API key` for this machine."""

    def __init__(self, path: Path | str = DEFAULT_KEY_PATH) -> None:
        self.path = Path(path).expanduser()

    def read(self) -> dict[str, str]:
        """Saved keys by provider; a missing file is an empty mapping."""
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ProviderKeyError(f"无法读取 API Key 文件: {self.path}") from exc
        if not isinstance(data, dict) or data.get("version") != KEY_FILE_VERSION:
            raise ProviderKeyError(f"API Key 文件版本不正确: {self.path}")
        providers = data.get("providers")
        if not isinstance(providers, dict):
            raise ProviderKeyError(f"API Key 文件格式不正确: {self.path}")
        keys: dict[str, str] = {}
        for name, value in providers.items():
            if not isinstance(name, str) or not name.strip():
                raise ProviderKeyError(f"API Key 文件格式不正确: {self.path}")
            if not isinstance(value, str) or not value.strip():
                raise ProviderKeyError(f"API Key 文件格式不正确: {self.path}")
            keys[name.strip().lower()] = value.strip()
        return keys

    def write(self, keys: Mapping[str, str]) -> None:
        """Replace the saved keys atomically with owner-only permissions."""
        normalized = _normalize(keys)
        payload = {
            "version": KEY_FILE_VERSION,
            "providers": dict(sorted(normalized.items())),
        }
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
            )
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
                os.chmod(self.path, 0o600)
            finally:
                Path(temporary).unlink(missing_ok=True)
        except OSError as exc:
            raise ProviderKeyError(f"无法写入 API Key 文件: {self.path}") from exc

    def set_key(self, provider: str, key: str) -> dict[str, str]:
        """Save one key and return the full mapping after the change."""
        keys = self.read()
        name = provider.strip().lower()
        if not name:
            raise ProviderKeyError("API Key 的 Provider 不能为空")
        value = key.strip()
        if value:
            _validate_key(name, value)
            keys[name] = value
        else:
            keys.pop(name, None)
        self.write(keys)
        return keys


def mask_key(key: str | None) -> str | None:
    """A short suffix the settings page can show without revealing the key."""
    if not key:
        return None
    return f"••••{key[-4:]}" if len(key) >= 8 else "••••"


def _normalize(keys: Mapping[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for provider, key in keys.items():
        name = str(provider).strip().lower()
        value = str(key).strip()
        if not name:
            raise ProviderKeyError("API Key 的 Provider 不能为空")
        if not value:
            continue
        _validate_key(name, value)
        normalized[name] = value
    return normalized


def _validate_key(provider: str, key: str) -> None:
    if len(key) > MAX_KEY_LENGTH:
        raise ProviderKeyError(f"{provider} 的 API Key 太长")
    if any(character.isspace() for character in key):
        raise ProviderKeyError(f"{provider} 的 API Key 不能包含空白字符")


__all__ = [
    "DEFAULT_KEY_PATH",
    "KEY_FILE_VERSION",
    "MAX_KEY_LENGTH",
    "ProviderKeyError",
    "ProviderKeyStore",
    "mask_key",
]
