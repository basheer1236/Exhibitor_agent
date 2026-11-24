"""
Unit tests for PostgreSQL configuration, connection manager, and schema parsing (Phase 1).
Verifies lenient error handling, configuration defaults, and SQL syntax.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from app.db.config import DatabaseSettings, FailurePolicy, get_db_settings
from app.db.connection import DatabaseManager


def test_database_settings_defaults(monkeypatch):
    """Verifies default settings structure and types."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_PORT", raising=False)
    monkeypatch.delenv("DB_FAILURE_POLICY", raising=False)

    settings = DatabaseSettings()
    assert settings.enabled is True
    assert settings.port == 5432
    assert settings.schema_name == "exhibitor_scraper"
    assert settings.failure_policy == FailurePolicy.LENIENT
    assert "user=postgres" in settings.conninfo
    assert "port=5432" in settings.conninfo


def test_database_settings_overrides(monkeypatch):
    """Verifies environment variable overrides."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "db.internal.net")
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    monkeypatch.setenv("POSTGRES_DB", "custom_trade_shows")
    monkeypatch.setenv("DB_FAILURE_POLICY", "strict")
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "false")

    settings = get_db_settings()
    assert settings.enabled is False
    assert settings.host == "db.internal.net"
    assert settings.port == 5433
    assert settings.database == "custom_trade_shows"
    assert settings.failure_policy == FailurePolicy.STRICT


def test_database_settings_database_url_override(monkeypatch):
    """Verifies that DATABASE_URL takes precedence and is used as conninfo."""
    neon_url = "postgresql://alex:AbC123dEf@ep-cool-fog-123456.us-east-2.aws.neon.tech/neondb?sslmode=require"
    monkeypatch.setenv("DATABASE_URL", neon_url)

    settings = get_db_settings()
    assert settings.database_url == neon_url
    assert settings.conninfo == neon_url


def test_database_disabled_ping():
    """Verifies that ping safely returns False when DB is disabled."""
    settings = DatabaseSettings(enabled=False)
    mgr = DatabaseManager(settings)
    alive, msg = mgr.ping()
    assert alive is False
    assert "disabled" in msg.lower()


def test_database_offline_ping():
    """Verifies that ping catches connection failures and returns cleanly."""
    settings = DatabaseSettings(enabled=True, connect_timeout=0.2)
    mgr = DatabaseManager(settings)

    with patch.object(mgr, "connection") as mock_conn:
        mock_conn.side_effect = RuntimeError("Network unreachable")
        alive, msg = mgr.ping()
        assert alive is False
        assert "Network unreachable" in msg


def test_schema_sql_exists_and_contains_required_tables():
    """Verifies that schema.sql is well-formed and defines all required tables."""
    schema_path = Path(__file__).parent.parent / "app" / "db" / "schema.sql"
    assert schema_path.exists(), "schema.sql must exist"

    sql = schema_path.read_text(encoding="utf-8")
    assert "CREATE SCHEMA IF NOT EXISTS exhibitor_scraper" in sql
    assert "CREATE TABLE IF NOT EXISTS exhibitor_scraper.scrape_jobs" in sql
    assert "CREATE TABLE IF NOT EXISTS exhibitor_scraper.exhibitors" in sql
    assert "CREATE TABLE IF NOT EXISTS exhibitor_scraper.scrape_job_exhibitors" in sql
    assert "CREATE TABLE IF NOT EXISTS exhibitor_scraper.rejected_exhibitors" in sql
    assert "identity_hash" in sql
    assert "first_seen_job_id" in sql
    assert "last_seen_job_id" in sql

