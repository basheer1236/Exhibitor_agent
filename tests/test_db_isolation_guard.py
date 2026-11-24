"""
tests/test_db_isolation_guard.py
Milestone 2: Database Isolation Guard Unit & Integration Test Suite.
Validates fail-closed protection, strict allowlisting, anti-TOCTOU pinning,
DNS spoofing rejection, and psycopg/libpq conninfo semantics.
"""

import os
from unittest.mock import MagicMock, patch
import psycopg.conninfo as ci
import pytest

from app.db.config import DatabaseSettings
from app.db.connection import DatabaseManager
from app.db.isolation import (
    DatabaseIsolationGuard,
    DatabaseIsolationSecurityError,
    APPROVED_DOCKER_HOST,
    STRICT_APPROVED_LITERAL_HOSTS,
)


@pytest.fixture(autouse=True)
def clean_db_env(monkeypatch):
    """Ensure environment is controlled for all isolation tests."""
    monkeypatch.delenv("ENABLE_DB_PERSISTENCE", raising=False)
    monkeypatch.delenv("ALLOW_DOCKER_TEST_DB", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)


# ---------------------------------------------------------------------------
# 1. Persistence Disabled by Default Tests
# ---------------------------------------------------------------------------

def test_persistence_disabled_by_default():
    """Verify that persistence is disabled by default and blocks connection verification."""
    settings = DatabaseSettings(enabled=True, host="localhost")
    # ENABLE_DB_PERSISTENCE is not set -> defaults to disabled
    assert not DatabaseIsolationGuard.is_persistence_enabled(settings)

    with pytest.raises(DatabaseIsolationSecurityError, match="disabled by default"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_persistence_disabled_explicit_false(monkeypatch):
    """Verify explicit ENABLE_DB_PERSISTENCE=false is rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "false")
    settings = DatabaseSettings(enabled=True, host="127.0.0.1")

    with pytest.raises(DatabaseIsolationSecurityError, match="disabled by default"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


# ---------------------------------------------------------------------------
# 2. Approved Literal Destinations (IPv4, IPv6, localhost)
# ---------------------------------------------------------------------------

def test_approved_ipv4_loopback(monkeypatch):
    """Verify literal 127.0.0.1 is approved and pinned with hostaddr."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://postgres:secret@127.0.0.1:5432/testdb",
    )

    pinned = DatabaseIsolationGuard.verify_and_pin_conninfo(settings)
    parsed = ci.conninfo_to_dict(pinned)

    assert parsed.get("hostaddr") == "127.0.0.1"
    assert parsed.get("host") == "127.0.0.1"
    assert parsed.get("dbname") == "testdb"


def test_approved_ipv6_loopback(monkeypatch):
    """Verify literal ::1 is approved and pinned with hostaddr."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://postgres:secret@[::1]:5432/testdb",
    )

    pinned = DatabaseIsolationGuard.verify_and_pin_conninfo(settings)
    parsed = ci.conninfo_to_dict(pinned)

    assert parsed.get("hostaddr") == "::1"
    assert parsed.get("dbname") == "testdb"


def test_approved_localhost_resolution(monkeypatch):
    """Verify localhost resolving to loopback is approved and pinned with hostaddr=127.0.0.1."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@localhost:5432/testdb?sslmode=verify-full",
    )

    # Mock DNS returning only loopback addresses
    mock_addrinfo = [(2, 1, 0, "", ("127.0.0.1", 5432)), (23, 1, 0, "", ("::1", 5432, 0, 0))]
    with patch("socket.getaddrinfo", return_value=mock_addrinfo):
        pinned = DatabaseIsolationGuard.verify_and_pin_conninfo(settings)

    parsed = ci.conninfo_to_dict(pinned)
    # Anti-TOCTOU: hostaddr is pinned to physical loopback IP
    assert parsed.get("hostaddr") == "127.0.0.1"
    # TLS verification preserved: host remains 'localhost' for SNI and cert check
    assert parsed.get("host") == "localhost"
    assert parsed.get("sslmode") == "verify-full"


# ---------------------------------------------------------------------------
# 3. Unapproved & Prohibited Cloud Destinations
# ---------------------------------------------------------------------------

def test_prohibited_production_neon_rejected(monkeypatch):
    """Verify production Neon cloud database endpoint is immediately blocked."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://neondb_owner:secret@ep-solitary-silence-bdscpfjq-pooler.c-8.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )

    with pytest.raises(DatabaseIsolationSecurityError, match="CRITICAL ISOLATION VIOLATION.*neon.tech"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_unapproved_public_hostname_rejected(monkeypatch):
    """Verify arbitrary public hostname is rejected (not in literal allowlist)."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@db.mycompany.com:5432/exhibitor_db",
    )

    with pytest.raises(DatabaseIsolationSecurityError, match="NOT in approved allowlist"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_arbitrary_hostname_resolving_to_loopback_rejected(monkeypatch):
    """Verify arbitrary hostname resolving to loopback is rejected because it is not in the allowlist."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@spoofed-host.org:5432/exhibitor_db",
    )

    # Even if DNS points to 127.0.0.1, the hostname must be rejected
    with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("127.0.0.1", 5432))]):
        with pytest.raises(DatabaseIsolationSecurityError, match="NOT in approved allowlist"):
            DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


# ---------------------------------------------------------------------------
# 4. DNS Failure & Spoofing Handling
# ---------------------------------------------------------------------------

def test_localhost_empty_dns_rejected(monkeypatch):
    """Verify localhost returning empty DNS answer is rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(enabled=True, host="localhost")

    with patch("socket.getaddrinfo", return_value=[]):
        with pytest.raises(DatabaseIsolationSecurityError, match="empty answers"):
            DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_localhost_mixed_dns_spoofing_rejected(monkeypatch):
    """Verify localhost returning mixed loopback and non-loopback IPs is rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(enabled=True, host="localhost")

    # Mixed resolution: loopback + external IP
    mock_mixed = [
        (2, 1, 0, "", ("127.0.0.1", 5432)),
        (2, 1, 0, "", ("198.51.100.25", 5432)),
    ]
    with patch("socket.getaddrinfo", return_value=mock_mixed):
        with pytest.raises(DatabaseIsolationSecurityError, match="DNS SPOOFING DETECTED.*non-loopback IP"):
            DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


# ---------------------------------------------------------------------------
# 5. Docker Isolated Test Service Handling
# ---------------------------------------------------------------------------

def test_approved_docker_test_service_accepted(monkeypatch):
    """Verify approved Docker service with ALLOW_DOCKER_TEST_DB=true within 172.28.0.0/16 is accepted."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    monkeypatch.setenv("ALLOW_DOCKER_TEST_DB", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://postgres:secret@postgres-test-isolated:5432/testdb",
    )

    with patch("socket.gethostbyname", return_value="172.28.0.5"):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("172.28.0.5", 5432))]):
            pinned = DatabaseIsolationGuard.verify_and_pin_conninfo(settings)

    parsed = ci.conninfo_to_dict(pinned)
    assert parsed.get("hostaddr") == "172.28.0.5"
    assert parsed.get("host") == "postgres-test-isolated"


def test_approved_docker_test_service_rejected_without_flag(monkeypatch):
    """Verify approved Docker service is rejected if ALLOW_DOCKER_TEST_DB is not set."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://postgres:secret@postgres-test-isolated:5432/testdb",
    )

    with pytest.raises(DatabaseIsolationSecurityError, match="requires ALLOW_DOCKER_TEST_DB=true"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_docker_service_outside_pinned_subnet_rejected(monkeypatch):
    """Verify Docker service resolving outside pinned 172.28.0.0/16 is rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    monkeypatch.setenv("ALLOW_DOCKER_TEST_DB", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://postgres:secret@postgres-test-isolated:5432/testdb",
    )

    # Resolves to 172.17.0.2 (default docker bridge, outside our pinned 172.28.0.0/16 test subnet)
    with patch("socket.gethostbyname", return_value="172.17.0.2"):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("172.17.0.2", 5432))]):
            with pytest.raises(DatabaseIsolationSecurityError, match="outside approved pinned subnet"):
                DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


# ---------------------------------------------------------------------------
# 6. DatabaseManager Integration & Fail-Closed Pre-Connection Tests
# ---------------------------------------------------------------------------

def test_database_manager_fails_closed_before_pool_creation(monkeypatch):
    """Verify DatabaseManager.get_pool() fails closed without attempting socket creation on unapproved target."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://neondb_owner:npg@ep-solitary-silence.us-east-2.aws.neon.tech/neondb",
    )
    mgr = DatabaseManager(settings=settings)

    # ConnectionPool must never be created
    with patch("psycopg_pool.ConnectionPool.__init__") as mock_pool_init:
        with pytest.raises(DatabaseIsolationSecurityError):
            mgr.get_pool()
        mock_pool_init.assert_not_called()


def test_database_manager_ping_and_connection_disabled_by_default():
    """Verify DatabaseManager.ping() and connection() cleanly fail when persistence is disabled."""
    settings = DatabaseSettings(enabled=False, host="localhost")
    mgr = DatabaseManager(settings=settings)

    alive, msg = mgr.ping()
    assert not alive
    assert "disabled" in msg.lower()

    with pytest.raises(RuntimeError, match="disabled"):
        with mgr.connection():
            pass


def test_database_manager_passes_pinned_conninfo_to_pool(monkeypatch):
    """Verify DatabaseManager passes the pinned conninfo with hostaddr to ConnectionPool."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@127.0.0.1:5432/testdb?sslmode=prefer",
    )
    mgr = DatabaseManager(settings=settings)

    with patch("psycopg_pool.ConnectionPool.__init__", return_value=None) as mock_pool_init:
        pool = mgr.get_pool()
        assert pool is not None
        mock_pool_init.assert_called_once()
        passed_conninfo = mock_pool_init.call_args[1]["conninfo"]
        parsed = ci.conninfo_to_dict(passed_conninfo)
        assert parsed["hostaddr"] == "127.0.0.1"
        assert parsed["dbname"] == "testdb"


# ---------------------------------------------------------------------------
# 7. Multi-Host and Pre-Existing Hostaddr Security Tests (Milestone 2.1)
# ---------------------------------------------------------------------------

def test_multi_host_connection_string_rejected(monkeypatch):
    """Verify that multi-host comma-separated connection strings are rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@localhost,127.0.0.1:5432/testdb",
    )

    with pytest.raises(DatabaseIsolationSecurityError, match="Multi-host connection string detected"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_multi_hostaddr_connection_string_rejected(monkeypatch):
    """Verify that multi-hostaddr comma-separated connection strings are rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@localhost:5432/testdb?hostaddr=127.0.0.1,127.0.0.2",
    )

    with pytest.raises(DatabaseIsolationSecurityError, match="Multi-hostaddr connection string detected"):
        DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_untrusted_conflicting_hostaddr_rejected(monkeypatch):
    """Verify that a pre-existing hostaddr conflicting with the verified destination is rejected."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    # Attacker specifies host=localhost but injects hostaddr=203.0.113.5 (external IP)
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@localhost:5432/testdb?hostaddr=203.0.113.5",
    )

    with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("127.0.0.1", 5432))]):
        with pytest.raises(DatabaseIsolationSecurityError, match="Pre-existing untrusted hostaddr.*conflicts"):
            DatabaseIsolationGuard.verify_and_pin_conninfo(settings)


def test_matching_pre_existing_hostaddr_accepted(monkeypatch):
    """Verify that a pre-existing hostaddr matching the verified destination is accepted."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@localhost:5432/testdb?hostaddr=127.0.0.1",
    )

    with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("127.0.0.1", 5432))]):
        pinned = DatabaseIsolationGuard.verify_and_pin_conninfo(settings)
    parsed = ci.conninfo_to_dict(pinned)
    assert parsed["hostaddr"] == "127.0.0.1"


# ---------------------------------------------------------------------------
# 8. Cached Connection Pool Invalidation & State Transition Tests (Milestone 2.1)
# ---------------------------------------------------------------------------

def test_cached_pool_invalidated_when_persistence_dynamically_disabled(monkeypatch):
    """Verify that an existing cached pool is closed and cannot be used if persistence is disabled."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@127.0.0.1:5432/testdb",
    )
    mgr = DatabaseManager(settings=settings)

    mock_pool = MagicMock()
    with patch("psycopg_pool.ConnectionPool.__init__", return_value=None):
        pool = mgr.get_pool()
        mgr._pool = mock_pool

    # Now simulate dynamically disabling persistence
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "false")
    settings.enabled = False

    # Calling get_pool() must close the stale pool and raise DatabaseIsolationSecurityError
    with pytest.raises(DatabaseIsolationSecurityError, match="disabled"):
        mgr.get_pool()

    mock_pool.close.assert_called_once()
    assert mgr._pool is None


def test_cached_pool_invalidated_when_configuration_changes(monkeypatch):
    """Verify that changing database destination closes the stale pool before creating a new one."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://user:pass@127.0.0.1:5432/testdb_1",
    )
    mgr = DatabaseManager(settings=settings)

    mock_pool_1 = MagicMock()
    with patch("psycopg_pool.ConnectionPool.__init__", return_value=None):
        mgr.get_pool()
        mgr._pool = mock_pool_1

    # Change destination settings to another approved host/port
    settings.database_url = "postgresql://user:pass@127.0.0.1:5433/testdb_2"

    with patch("psycopg_pool.ConnectionPool.__init__", return_value=None):
        mgr.get_pool()

    # Previous pool must have been closed
    mock_pool_1.close.assert_called_once()


# ---------------------------------------------------------------------------
# 9. TLS Hostname Preservation & Direct DNS-Bypass Execution Test
# ---------------------------------------------------------------------------

def test_tls_hostname_preservation_with_verify_full(monkeypatch):
    """Verify that conninfo preserves host for TLS certificate verification while pinning hostaddr."""
    monkeypatch.setenv("ENABLE_DB_PERSISTENCE", "true")
    settings = DatabaseSettings(
        enabled=True,
        database_url="postgresql://app_user:secret_pass@localhost:5432/secure_db?sslmode=verify-full&sslrootcert=/path/to/root.crt",
    )

    with patch("socket.getaddrinfo", return_value=[(2, 1, 0, "", ("127.0.0.1", 5432))]):
        pinned = DatabaseIsolationGuard.verify_and_pin_conninfo(settings)

    parsed = ci.conninfo_to_dict(pinned)
    # 1. Pinned physical connection destination (eliminates DNS rebinding / TOCTOU)
    assert parsed["hostaddr"] == "127.0.0.1"
    # 2. Preserved TLS SNI and server certificate verification hostname
    assert parsed["host"] == "localhost"
    # 3. Preserved TLS verification parameters
    assert parsed["sslmode"] == "verify-full"
    assert parsed["sslrootcert"] == "/path/to/root.crt"
    assert parsed["user"] == "app_user"
    assert parsed["dbname"] == "secure_db"

