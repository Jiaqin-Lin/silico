from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    model: str | None = None
    providers_file: str | None = None
    models_file: str | None = None
    sessions_dir: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        """Read the environment once; blank values count as unset."""
        load_dotenv()
        return cls(
            model=os.getenv("MODEL") or None,
            providers_file=os.getenv("PROVIDERS_FILE") or None,
            models_file=os.getenv("MODELS_FILE") or None,
            sessions_dir=os.getenv("SESSIONS_DIR") or None,
        )

    def sessions_path(self) -> Path:
        """Where session files live, unless `SESSIONS_DIR` says otherwise."""
        if self.sessions_dir:
            return Path(self.sessions_dir).expanduser()
        return Path.home() / ".reuben-agent" / "sessions"

    def require_model(self) -> str:
        """The default model; a runtime without one cannot answer anything."""
        if not self.model:
            raise RuntimeError(
                "MODEL is not set; copy .env.example to .env and fill it in"
            )
        return self.model
