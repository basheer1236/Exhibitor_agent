"""
app/db/config.py
Database configuration loader using environment variables via pydantic.
Never hardcodes credentials; supports configurable failure policies.
"""

import os
from enum import Enum
from typing import Optional
from pathlib import Path
from dotenv import load_dotenv
from pydantic import BaseModel, Field

# Load from .env if present (robust path resolution)
_env_path = Path(__file__).resolve().parent.parent.parent / ".env"
if _env_path.exists():
    load_dotenv(dotenv_path=_env_path)
else:
    load_dotenv()


class FailurePolicy(str, Enum):
    LENIENT = "lenient"  # Log error and continue; scraping never crashes if DB fails
    STRICT = "strict"    # Raise exception and abort on database failure


class DatabaseSettings(BaseModel):
    enabled: bool = Field(
        default_factory=lambda: os.getenv("ENABLE_DB_PERSISTENCE", "true").lower() in ("true", "1", "yes")
    )
    database_url: Optional[str] = Field(
        default_factory=lambda: os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")
    )
    host: str = Field(default_factory=lambda: os.getenv("POSTGRES_HOST", "localhost"))
    port: int = Field(default_factory=lambda: int(os.getenv("POSTGRES_PORT", "5432")))
    database: str = Field(default_factory=lambda: os.getenv("POSTGRES_DB", "exhibitor_db"))
    user: str = Field(default_factory=lambda: os.getenv("POSTGRES_USER", "postgres"))
    password: str = Field(default_factory=lambda: os.getenv("POSTGRES_PASSWORD", ""))
    schema_name: str = Field(default_factory=lambda: os.getenv("POSTGRES_SCHEMA", "exhibitor_scraper"))
    sslmode: str = Field(default_factory=lambda: os.getenv("POSTGRES_SSLMODE", "prefer"))
    min_pool_size: int = Field(default_factory=lambda: int(os.getenv("POSTGRES_MIN_CONN", "1")))
    max_pool_size: int = Field(default_factory=lambda: int(os.getenv("POSTGRES_MAX_CONN", "10")))
    connect_timeout: float = Field(default_factory=lambda: float(os.getenv("POSTGRES_CONNECT_TIMEOUT", "5.0")))
    failure_policy: FailurePolicy = Field(
        default_factory=lambda: FailurePolicy(os.getenv("DB_FAILURE_POLICY", "lenient").lower())
    )

    @property
    def conninfo(self) -> str:
        """Constructs a libpq connection string or returns the database URL."""
        if self.database_url:
            return self.database_url.strip()
        auth = f"user={self.user}"
        if self.password:
            auth += f" password={self.password}"
        return (
            f"host={self.host} port={self.port} dbname={self.database} "
            f"{auth} sslmode={self.sslmode} connect_timeout={int(self.connect_timeout)}"
        )


def get_db_settings() -> DatabaseSettings:
    """Returns singleton-like fresh settings from environment."""
    return DatabaseSettings()

