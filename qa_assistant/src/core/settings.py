"""Settings of the review workflow, read from the environment."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ASSISTANT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    sut_path: Path
    catalogue_path: Path
    database_path: Path
    sut_revision: str | None
    maintainers: frozenset[str]

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        def path(name: str, default: Path) -> Path:
            return Path(env.get(name) or default)

        return cls(
            sut_path=path("SUT_CHECKOUT_PATH", ASSISTANT_ROOT.parent),
            catalogue_path=path("CATALOGUE_PATH", ASSISTANT_ROOT / "docs" / "data"),
            database_path=path(
                "WORKFLOW_DATABASE_PATH", ASSISTANT_ROOT / ".data" / "workflow.sqlite3"
            ),
            sut_revision=env.get("SUT_REVISION") or None,
            maintainers=frozenset(
                name.strip()
                for name in env.get("MAINTAINERS", "").split(",")
                if name.strip()
            ),
        )
