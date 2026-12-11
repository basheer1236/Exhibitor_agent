"""
Pytest configuration and unit-test persistence isolation fixtures.
"""

from pathlib import Path
from unittest.mock import NonCallableMock
import pytest

from app.db.repository import ExhibitorPostgresRepository, PersistenceResult

_DB_TEST_MODULES = {
    "test_db_isolation_guard.py",
    "test_postgres_connection.py",
    "test_postgres_persistence.py",
}


@pytest.fixture(autouse=True)
def _isolate_unit_test_db_persistence(request, monkeypatch):
    """
    Prevent non-DB unit/workflow tests from initializing PostgreSQL connections
    against the environment's Neon URL while leaving dedicated DB, isolation,
    and mock-db_manager persistence tests untouched.
    """
    module_name = Path(str(request.node.fspath)).name
    if module_name in _DB_TEST_MODULES:
        return
    if any(request.node.get_closest_marker(m) for m in ("db", "postgres", "database")):
        return

    orig_persist = ExhibitorPostgresRepository.persist_scrape_result

    def _noop_persist(self, result, job_id="", rejected_records=None, **kwargs):
        if isinstance(getattr(self, "db_manager", None), NonCallableMock):
            return orig_persist(self, result, job_id=job_id, rejected_records=rejected_records, **kwargs)
        return PersistenceResult(
            job_id=job_id or "",
            total_extracted=len(result.records) if result and getattr(result, "records", None) else 0,
            persistence_status="NOT_CONFIGURED",
        )

    monkeypatch.setattr(ExhibitorPostgresRepository, "persist_scrape_result", _noop_persist)
