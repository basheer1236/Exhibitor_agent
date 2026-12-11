"""
app/db/connection.py
Thread-safe PostgreSQL connection pooling and schema initialization using psycopg v3.
"""

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Generator, Optional, Tuple

import psycopg
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.db.config import DatabaseSettings, get_db_settings

logger = logging.getLogger(__name__)

SCHEMA_SQL_PATH = Path(__file__).parent / "schema.sql"


class DatabaseManager:
    """Manages connection pooling and lifecycle for PostgreSQL."""

    def __init__(self, settings: Optional[DatabaseSettings] = None):
        self.settings = settings or get_db_settings()
        self._pool: Optional[ConnectionPool] = None
        self._schema_initialized: bool = False
        self._pinned_conninfo: Optional[str] = None

    def get_pool(self) -> ConnectionPool:
        """Returns or initializes the psycopg connection pool."""
        from app.db.isolation import DatabaseIsolationGuard, DatabaseIsolationSecurityError

        # Enforce fail-closed database isolation guard on every pool access
        if not DatabaseIsolationGuard.is_persistence_enabled(self.settings):
            if self._pool is not None:
                self.close()
            raise DatabaseIsolationSecurityError(
                "DATABASE ISOLATION: Database persistence is disabled in configuration."
            )

        pinned_conninfo = DatabaseIsolationGuard.verify_and_pin_conninfo(self.settings)

        # Invalidate existing pool if settings/destination changed
        if self._pool is not None and self._pinned_conninfo != pinned_conninfo:
            logger.warning("Database configuration changed. Closing stale connection pool.")
            self.close()

        if self._pool is None:
            self._pinned_conninfo = pinned_conninfo
            if self.settings.database_url:
                logger.info(
                    "Initializing PostgreSQL connection pool via DATABASE_URL (schema: %s)",
                    self.settings.schema_name,
                )
            else:
                logger.info(
                    "Initializing PostgreSQL connection pool (%s:%s/%s, schema: %s)",
                    self.settings.host,
                    self.settings.port,
                    self.settings.database,
                    self.settings.schema_name,
                )
            # Add TCP keepalives to prevent serverless Neon / AWS proxy idle disconnects
            keepalive_conninfo = pinned_conninfo
            if "keepalives" not in keepalive_conninfo:
                if "?" in keepalive_conninfo:
                    keepalive_conninfo = f"{keepalive_conninfo}&keepalives=1&keepalives_idle=20&keepalives_interval=5&keepalives_count=3"
                else:
                    keepalive_conninfo = f"{keepalive_conninfo} keepalives=1 keepalives_idle=20 keepalives_interval=5 keepalives_count=3"

            self._pool = ConnectionPool(
                conninfo=keepalive_conninfo,
                min_size=0,
                max_size=self.settings.max_pool_size,
                timeout=self.settings.connect_timeout,
                max_idle=20.0,
                check=ConnectionPool.check_connection,
                open=True,
                kwargs={"row_factory": dict_row},
            )
        return self._pool

    def close(self) -> None:
        """Closes the connection pool."""
        if self._pool is not None:
            try:
                self._pool.close()
            except Exception as exc:
                logger.debug("Error closing connection pool: %s", exc)
            finally:
                self._pool = None
                self._schema_initialized = False
                self._pinned_conninfo = None

    def ping(self) -> Tuple[bool, str]:
        """Performs a fast ping test to verify database connectivity."""
        from app.db.isolation import DatabaseIsolationGuard
        if not DatabaseIsolationGuard.is_persistence_enabled(self.settings):
            return False, "Database persistence is disabled in settings"
        try:
            with self.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 AS alive;")
                    row = cur.fetchone()
                    if row and row.get("alive") == 1:
                        return True, "Connected"
            return False, "No response from database"
        except Exception as exc:
            return False, str(exc)

    def initialize_schema(self, force: bool = False) -> Tuple[bool, str]:
        """
        Executes schema.sql to ensure exhibitor_scraper schema and tables exist.
        Idempotent (uses IF NOT EXISTS).
        """
        if self._schema_initialized and not force:
            return True, "Schema already verified"

        if not SCHEMA_SQL_PATH.exists():
            return False, f"Schema file not found at {SCHEMA_SQL_PATH}"

        sql_content = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        try:
            with self.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql_content)
                conn.commit()
            self._schema_initialized = True
            logger.info("Database schema initialized successfully (%s)", self.settings.schema_name)
            return True, "Schema initialized successfully"
        except Exception as exc:
            err_msg = f"Failed to initialize schema: {exc}"
            logger.error(err_msg)
            return False, err_msg

    @contextmanager
    def connection(self) -> Generator[Connection, None, None]:
        """Context manager yielding a pooled connection."""
        from app.db.isolation import DatabaseIsolationGuard
        if not DatabaseIsolationGuard.is_persistence_enabled(self.settings):
            raise RuntimeError("Database persistence is disabled in configuration")

        pool = self.get_pool()
        with pool.connection() as conn:
            yield conn


# Global singleton instance for app-wide reuse
_default_db_manager: Optional[DatabaseManager] = None


def get_db_manager() -> DatabaseManager:
    global _default_db_manager
    if _default_db_manager is None:
        _default_db_manager = DatabaseManager()
    return _default_db_manager

