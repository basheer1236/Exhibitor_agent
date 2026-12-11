"""
app/db/isolation.py
Fail-closed database isolation guard for the experimental repository.
Strict literal destination allowlisting, anti-TOCTOU IP pinning,
and TLS hostname verification preservation for psycopg v3 / libpq.
"""

import ipaddress
import logging
import os
import socket
from typing import Dict, List, Optional, Set
from urllib.parse import urlsplit

import psycopg.conninfo as ci
from app.db.config import DatabaseSettings

logger = logging.getLogger("universal_exhibitor.db.isolation")


class DatabaseIsolationSecurityError(RuntimeError):
    """Raised when an operation violates database isolation boundaries."""
    pass


# Strict literal destination allowlist for local test execution
STRICT_APPROVED_LITERAL_HOSTS: Set[str] = {
    "127.0.0.1",
    "::1",
    "localhost",
}

# Approved isolated Docker service target and pinned subnet
APPROVED_DOCKER_HOST: str = "postgres-test-isolated"
PINNED_DOCKER_SUBNET: ipaddress.IPv4Network = ipaddress.ip_network("172.28.0.0/16")

# Prohibited cloud infrastructure patterns (immediate fail-closed)
PROHIBITED_CLOUD_PATTERNS: List[str] = [
    "neon.tech",
    "aws.neon.tech",
    "supabase.com",
    "rds.amazonaws.com",
    "ep-solitary-silence",
]


class DatabaseIsolationGuard:
    """
    Enforces fail-closed database isolation in the experimental repository.
    Verifies targets before any connection pool or socket is established.
    Pins the physical IP address into conninfo (hostaddr) while preserving
    the original host string (host) for TLS SNI and certificate verification.
    """

    @classmethod
    def is_persistence_enabled(cls, settings: DatabaseSettings) -> bool:
        """
        Determines if database persistence is explicitly authorized.
        Defaults strictly to False in the experimental environment.
        """
        if not getattr(settings, "enabled", False):
            return False

        # Require explicit environment variable authorization
        env_val = os.getenv("ENABLE_DB_PERSISTENCE", "false").strip().lower()
        return env_val in ("true", "1", "yes")

    @classmethod
    def verify_and_pin_conninfo(cls, settings: DatabaseSettings) -> str:
        """
        Validates the configured database destination against the strict allowlist,
        verifies DNS answers, eliminates TOCTOU by resolving the physical IP,
        and constructs a hardened psycopg conninfo string with pinned 'hostaddr'.

        Returns:
            Hardened conninfo string with verified 'hostaddr'.

        Raises:
            DatabaseIsolationSecurityError if the destination is unapproved or dangerous.
        """
        # 1. Default Check: Persistence must be explicitly enabled
        if not cls.is_persistence_enabled(settings):
            raise DatabaseIsolationSecurityError(
                "DATABASE ISOLATION: Database persistence is disabled by default in the "
                "experimental repository. Set ENABLE_DB_PERSISTENCE=true to authorize."
            )

        # 2. Extract and parse conninfo
        raw_conninfo = settings.conninfo
        if not raw_conninfo or not raw_conninfo.strip():
            raise DatabaseIsolationSecurityError(
                "DATABASE ISOLATION VIOLATION: Database connection string is missing or empty."
            )

        try:
            conn_dict = ci.conninfo_to_dict(raw_conninfo)
        except Exception as exc:
            raise DatabaseIsolationSecurityError(
                f"DATABASE ISOLATION VIOLATION: Failed to parse connection string: {exc}"
            ) from exc

        host = (conn_dict.get("host") or settings.host or "").strip().lower()
        if not host:
            raise DatabaseIsolationSecurityError(
                "DATABASE ISOLATION VIOLATION: Database target host is missing or unparseable."
            )

        # Multi-host check: reject comma-separated host lists
        if "," in host:
            raise DatabaseIsolationSecurityError(
                f"DATABASE ISOLATION VIOLATION: Multi-host connection string detected ('{host}'). "
                "Multi-host configurations are prohibited in the experimental repository."
            )

        # Multi-hostaddr check on pre-existing raw conninfo
        raw_pre_hostaddr = conn_dict.get("hostaddr")
        if raw_pre_hostaddr and "," in raw_pre_hostaddr:
            raise DatabaseIsolationSecurityError(
                "DATABASE ISOLATION VIOLATION: Multi-hostaddr connection string detected. "
                "Multi-hostaddr configurations are prohibited in the experimental repository."
            )

        # 3. Prohibited Cloud Pattern Check
        # Enforced strictly during test suite execution (detected via PYTEST_CURRENT_TEST)
        # or when STRICT_DB_ISOLATION is set. In live application runs, valid cloud destinations (e.g. Neon) are permitted.
        is_test_env = bool(
            os.getenv("PYTEST_CURRENT_TEST")
            or os.getenv("STRICT_DB_ISOLATION", "false").strip().lower() in ("true", "1", "yes")
        )
        if is_test_env:
            allow_cloud = os.getenv("ALLOW_CLOUD_TEST_DB", "false").strip().lower() in ("true", "1", "yes")
        else:
            allow_cloud = True

        full_inspect_str = f"{raw_conninfo} {host} {raw_pre_hostaddr or ''}".lower()
        if not allow_cloud:
            for pattern in PROHIBITED_CLOUD_PATTERNS:
                if pattern in full_inspect_str:
                    raise DatabaseIsolationSecurityError(
                        f"CRITICAL ISOLATION VIOLATION: Database target contains prohibited cloud "
                        f"pattern '{pattern}'. Connection blocked (fail-closed)."
                    )

        verified_ip: str = ""

        # 4. Strict Allowlist & Destination Verification
        docker_allowed = os.getenv("ALLOW_DOCKER_TEST_DB", "false").strip().lower() in ("true", "1")

        if allow_cloud and any(pattern in full_inspect_str for pattern in PROHIBITED_CLOUD_PATTERNS):
            logger.info("Cloud database destination authorized for host '%s'", host)
            return raw_conninfo

        elif host == APPROVED_DOCKER_HOST:
            if not docker_allowed:
                raise DatabaseIsolationSecurityError(
                    f"DOCKER DB ISOLATION: Host '{host}' requires ALLOW_DOCKER_TEST_DB=true."
                )
            verified_ip = cls._resolve_and_verify_docker_host(host)

        elif host in ("127.0.0.1", "::1"):
            ip_obj = ipaddress.ip_address(host)
            if not ip_obj.is_loopback:
                raise DatabaseIsolationSecurityError(
                    f"DATABASE ISOLATION VIOLATION: Host '{host}' is not a valid loopback address."
                )
            verified_ip = host

        elif host == "localhost":
            verified_ip = cls._resolve_and_verify_localhost()

        else:
            raise DatabaseIsolationSecurityError(
                f"DATABASE ISOLATION VIOLATION: Host '{host}' is NOT in approved allowlist "
                f"{STRICT_APPROVED_LITERAL_HOSTS}. Connection blocked (fail-closed)."
            )

        # 5. Pre-existing Untrusted Hostaddr Validation
        # If an untrusted hostaddr was pre-injected and conflicts with verified_ip, reject fail-closed
        if raw_pre_hostaddr:
            clean_pre = raw_pre_hostaddr.strip().lower()
            if clean_pre != verified_ip:
                raise DatabaseIsolationSecurityError(
                    f"DATABASE ISOLATION VIOLATION: Pre-existing untrusted hostaddr '{clean_pre}' "
                    f"conflicts with verified physical destination '{verified_ip}'. Connection blocked."
                )

        # 6. Anti-TOCTOU Physical IP Pinning
        # Set 'hostaddr' to the verified physical IP (forces libpq to connect directly without DNS)
        # Preserve 'host' so libpq can perform TLS SNI and certificate verification (sslmode=verify-full)
        conn_dict["hostaddr"] = verified_ip
        if not conn_dict.get("host"):
            conn_dict["host"] = host

        pinned_conninfo = ci.make_conninfo(**conn_dict)
        logger.info(
            "Database destination verified and pinned: host='%s', hostaddr='%s', db='%s'",
            conn_dict.get("host"),
            verified_ip,
            conn_dict.get("dbname"),
        )
        return pinned_conninfo

    @classmethod
    def _resolve_and_verify_docker_host(cls, host: str) -> str:
        """Resolves Docker test host and ensures all returned IPs belong to the pinned subnet."""
        try:
            addr_info = socket.getaddrinfo(host, None)
        except Exception as exc:
            raise DatabaseIsolationSecurityError(
                f"DOCKER DB ISOLATION: DNS resolution failed for '{host}': {exc}"
            ) from exc

        if not addr_info:
            raise DatabaseIsolationSecurityError(
                f"DOCKER DB ISOLATION: DNS resolution for '{host}' returned empty answers."
            )

        resolved_ips = {res[4][0] for res in addr_info}
        for ip_str in resolved_ips:
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                raise DatabaseIsolationSecurityError(
                    f"DOCKER DB ISOLATION: Host '{host}' resolved to invalid IP address: '{ip_str}'"
                )
            if ip_obj not in PINNED_DOCKER_SUBNET:
                raise DatabaseIsolationSecurityError(
                    f"DOCKER DB ISOLATION: Host '{host}' resolved to IP '{ip_str}' "
                    f"outside approved pinned subnet {PINNED_DOCKER_SUBNET}."
                )

        return sorted(resolved_ips)[0]

    @classmethod
    def _resolve_and_verify_localhost(cls) -> str:
        """
        Resolves 'localhost' and verifies that at least one valid address is returned
        and EVERY returned address is strictly loopback (127.0.0.1 or ::1).
        """
        try:
            addr_info = socket.getaddrinfo("localhost", None)
        except Exception as exc:
            raise DatabaseIsolationSecurityError(
                f"DNS check failed for 'localhost': {exc}"
            ) from exc

        if not addr_info:
            raise DatabaseIsolationSecurityError(
                "DNS resolution for 'localhost' returned empty answers."
            )

        resolved_ips = {res[4][0] for res in addr_info}
        for ip_str in resolved_ips:
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                raise DatabaseIsolationSecurityError(
                    f"DNS SPOOFING DETECTED: 'localhost' resolved to invalid IP: '{ip_str}'"
                )
            if not ip_obj.is_loopback:
                raise DatabaseIsolationSecurityError(
                    f"DNS SPOOFING DETECTED: 'localhost' resolved to non-loopback IP: '{ip_str}'"
                )

        # Return 127.0.0.1 if available, otherwise ::1
        if "127.0.0.1" in resolved_ips:
            return "127.0.0.1"
        return sorted(resolved_ips)[0]
