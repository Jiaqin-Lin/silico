from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    skills_dir: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        return cls(
            database_url=os.getenv("DATABASE_URL") or None,
            model=os.getenv("MODEL") or None,
            api_key=os.getenv("API_KEY") or None,
            base_url=os.getenv("BASE_URL") or None,
            skills_dir=os.getenv("SKILLS_DIR") or None,
        )

    def require_database_url(self) -> str:
        if not self.database_url:
            raise RuntimeError(
                "DATABASE_URL is not set; add it to .env (see .env.example)"
            )
        return self.database_url

    def require_model(self) -> str:
        if not self.model:
            raise RuntimeError(
                "MODEL is not set; copy .env.example to .env and fill it in"
            )
        return self.model
