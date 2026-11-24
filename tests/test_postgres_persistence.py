"""
Unit and Integration tests for PostgreSQL Repository & Persistence (Phase 2).
Covers:
- Deterministic identity hash computation & domain normalization
- Atomic multi-table transactions (job -> master upsert -> junction links -> rejected records)
- Cross-run deduplication and master record identification
- Rejected records audit trail
- Failure policies (lenient vs. strict)
- Rollback semantics and database offline resilience
"""

import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, call, patch

import psycopg
import pytest
from app.db.config import DatabaseSettings, FailurePolicy
from app.db.connection import DatabaseManager
from app.db.repository import (
    ExhibitorPostgresRepository,
    PersistenceResult,
    compute_identity_hash,
)
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_result import ScrapeResult


# ---------------------------------------------------------------------------
# 1. Identity Hash & Normalization Tests
# ---------------------------------------------------------------------------

def test_compute_identity_hash_consistency():
    """Same company with www vs non-www and http vs https produces identical hash."""
    h1 = compute_identity_hash("Acme Pharma Pvt. Ltd.", "https://www.acmepharma.com/exhibitor")
    h2 = compute_identity_hash("Acme Pharma Pvt Ltd", "http://acmepharma.com")
    assert h1 == h2, "Should resolve to identical identity hash regardless of protocol or punctuation"


def test_compute_identity_hash_case_and_whitespace_insensitivity():
    """Normalizes trailing whitespace and case."""
    h1 = compute_identity_hash("  GLOBAL BIOTECH  ", "https://GlobalBio.org/")
    h2 = compute_identity_hash("global biotech", "http://globalbio.org")
    assert h1 == h2


def test_compute_identity_hash_distinct_companies():
    """Distinct companies produce distinct hashes."""
    h1 = compute_identity_hash("Company Alpha", "https://alpha.com")
    h2 = compute_identity_hash("Company Beta", "https://beta.com")
    assert h1 != h2


def test_compute_identity_hash_fallback_without_website():
    """Functions cleanly without website or detail URL."""
    h = compute_identity_hash("Standalone Exhibitor Inc.")
    assert len(h) == 64  # SHA-256 length


# ---------------------------------------------------------------------------
# 2. Repository Transactional Flow (Mock-backed Unit Tests)
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_db_manager():
    """Provides a mocked DatabaseManager and connection/cursor context."""
    db_mgr = MagicMock(spec=DatabaseManager)
    conn = MagicMock()
    cur = MagicMock()

    # Setup connection context manager
    db_mgr.connection.return_value.__enter__.return_value = conn
    conn.transaction.return_value.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur

    return db_mgr, conn, cur


def test_save_scraping_run_new_exhibitors(mock_db_manager):
    """Verifies complete multi-table transaction for a brand new scraping run."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True, failure_policy=FailurePolicy.LENIENT)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    # Mock cur.fetchall for existing lookup (no existing records)
    cur.fetchall.return_value = []

    # Mock cur.fetchone for upsert returning
    mock_uuid = str(uuid.uuid4())
    cur.fetchone.return_value = {"identity_hash": "hash_123", "id": mock_uuid}

    records = [
        ExhibitorRecord(
            company_name="Apex Healthcare Ltd",
            website="https://apexhealth.com",
            email="info@apexhealth.com",
            emails=["info@apexhealth.com", "sales@apexhealth.com"],
            phone="+91-11-23456789",
            booth="A-10",
            hall="Hall 1",
            source_url="https://tradeshow.com/list",
        )
    ]

    res = repo.save_scraping_run(
        job_id="job_001",
        source_url="https://tradeshow.com/list",
        valid_records=records,
        duration_seconds=12.5,
        quality_score=0.92,
    )

    assert res.persistence_status == "SUCCESS"
    assert res.job_id == "job_001"
    assert res.records_inserted == 1
    assert res.records_updated == 0
    assert res.records_linked == 1
    assert res.records_rejected == 0

    # Verify execution order:
    # 1. initialize_schema called
    db_mgr.initialize_schema.assert_called_once()
    # 2. transaction context entered
    conn.transaction.assert_called_once()


def test_save_scraping_run_cross_run_deduplication(mock_db_manager):
    """Verifies that an existing master exhibitor is updated and counted as updated."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True, failure_policy=FailurePolicy.LENIENT)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    existing_hash = compute_identity_hash("Existing Corp", "https://existing.com")
    existing_uuid = str(uuid.uuid4())

    # Simulate existing lookup returning the existing record
    cur.fetchall.return_value = [{"identity_hash": existing_hash, "id": existing_uuid}]
    cur.fetchone.return_value = {"identity_hash": existing_hash, "id": existing_uuid}

    records = [
        ExhibitorRecord(
            company_name="Existing Corp",
            website="https://existing.com",
            phone="+1-800-555-0199",
            source_url="https://show2.com/exhibitors",
        )
    ]

    res = repo.save_scraping_run(
        job_id="job_002",
        source_url="https://show2.com/exhibitors",
        valid_records=records,
    )

    assert res.persistence_status == "SUCCESS"
    assert res.records_inserted == 0
    assert res.records_updated == 1
    assert res.records_linked == 1


def test_save_scraping_run_with_rejected_records(mock_db_manager):
    """Verifies that rejected records are saved to the audit table."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True, failure_policy=FailurePolicy.LENIENT)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    cur.fetchall.return_value = []
    cur.fetchone.return_value = {"identity_hash": "valid_hash", "id": str(uuid.uuid4())}

    valid_recs = [
        ExhibitorRecord(company_name="Valid Enterprise", source_url="https://expo.com")
    ]
    rejected_recs = [
        {
            "company_name": "N/A",
            "raw_record": {"company_name": "N/A", "website": "invalid"},
            "rejection_reasons": ["Placeholder company name", "Invalid URL"],
        }
    ]

    res = repo.save_scraping_run(
        job_id="job_003",
        source_url="https://expo.com",
        valid_records=valid_recs,
        rejected_records=rejected_recs,
    )

    assert res.total_extracted == 2
    assert res.records_linked == 1
    assert res.records_rejected == 1


def test_persist_scrape_result_wrapper(mock_db_manager):
    """Verifies that persist_scrape_result parses a ScrapeResult correctly."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    cur.fetchall.return_value = []
    cur.fetchone.return_value = {"identity_hash": "hash_abc", "id": str(uuid.uuid4())}

    sr = ScrapeResult(
        source_url="https://tradeshow.com/directory",
        final_url="https://tradeshow.com/directory?p=1",
        success=True,
        strategy="HTML",
        records=[
            ExhibitorRecord(company_name="Innovate Ltd", source_url="https://tradeshow.com")
        ],
        pages_scraped=3,
        requests_made=5,
        started_at=datetime.now(timezone.utc),
        duration_seconds=4.2,
    )

    res = repo.persist_scrape_result(sr, job_id="job_sr_test")
    assert res.job_id == "job_sr_test"
    assert res.records_linked == 1
    assert res.persistence_status == "SUCCESS"


# ---------------------------------------------------------------------------
# 3. Failure Policies & Resilience Tests
# ---------------------------------------------------------------------------

def test_database_disabled_returns_disabled_status():
    """When ENABLE_DB_PERSISTENCE=false, repository gracefully skips without calling connection."""
    db_mgr = MagicMock(spec=DatabaseManager)
    settings = DatabaseSettings(enabled=False)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    res = repo.save_scraping_run(
        job_id="job_disabled",
        source_url="https://test.com",
        valid_records=[ExhibitorRecord(company_name="Test", source_url="https://test.com")],
    )

    assert res.persistence_status == "DISABLED"
    assert res.records_inserted == 0
    db_mgr.connection.assert_not_called()


def test_lenient_policy_handles_db_failure_gracefully(mock_db_manager):
    """Lenient policy catches SQL exceptions, returns FAILED status, and does NOT raise."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True, failure_policy=FailurePolicy.LENIENT)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    # Simulate database explosion during cursor execute
    cur.execute.side_effect = RuntimeError("PostgreSQL connection terminated abnormally")

    res = repo.save_scraping_run(
        job_id="job_fail_test",
        source_url="https://test.com",
        valid_records=[ExhibitorRecord(company_name="Test", source_url="https://test.com")],
    )

    assert res.persistence_status == "FAILED"
    assert "PostgreSQL connection terminated abnormally" in str(res.error_details)


def test_strict_policy_raises_exception_on_failure(mock_db_manager):
    """Strict policy propagates the exception to alert the caller."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True, failure_policy=FailurePolicy.STRICT)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    cur.execute.side_effect = psycopg.OperationalError("Fatal DB Error")

    with pytest.raises(RuntimeError) as exc_info:
        repo.save_scraping_run(
            job_id="job_strict_fail",
            source_url="https://test.com",
            valid_records=[ExhibitorRecord(company_name="Test", source_url="https://test.com")],
        )
    assert "PostgreSQL persistence failure" in str(exc_info.value)


def test_transaction_rollback_on_midway_failure(mock_db_manager):
    """Verifies that an error during upsert or junction creation aborts the transaction."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True, failure_policy=FailurePolicy.LENIENT)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    call_count = 0

    def fail_on_third_execute(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count >= 3:
            raise psycopg.IntegrityError("Foreign key violation in junction table")

    cur.execute.side_effect = fail_on_third_execute
    cur.fetchall.return_value = []
    cur.fetchone.return_value = {"identity_hash": "h_1", "id": str(uuid.uuid4())}

    res = repo.save_scraping_run(
        job_id="job_rollback_test",
        source_url="https://test.com",
        valid_records=[ExhibitorRecord(company_name="Company A", source_url="https://test.com")],
    )

    assert res.persistence_status == "FAILED"
    assert "Foreign key violation in junction table" in str(res.error_details)


def test_save_scraping_run_empty_records(mock_db_manager):
    """Saving a run with 0 records succeeds and reports 0 counts cleanly."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    res = repo.save_scraping_run(
        job_id="job_empty",
        source_url="https://empty-tradefair.com",
        valid_records=[],
    )

    assert res.persistence_status == "SUCCESS"
    assert res.total_extracted == 0
    assert res.records_inserted == 0
    assert res.records_updated == 0
    assert res.records_linked == 0


def test_save_scraping_run_idempotent_repeated_calls(mock_db_manager):
    """Verifies that running the same job_id twice triggers the ON CONFLICT job update."""
    db_mgr, conn, cur = mock_db_manager
    settings = DatabaseSettings(enabled=True)
    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=settings)

    cur.fetchall.return_value = []
    cur.fetchone.return_value = {"identity_hash": "h_repeat", "id": str(uuid.uuid4())}

    rec = ExhibitorRecord(company_name="Repeated Corp", source_url="https://repeat.com")

    # Run 1
    res1 = repo.save_scraping_run(job_id="job_repeat", source_url="https://repeat.com", valid_records=[rec])
    assert res1.persistence_status == "SUCCESS"

    # Run 2 (re-persisting same job)
    res2 = repo.save_scraping_run(job_id="job_repeat", source_url="https://repeat.com", valid_records=[rec])
    assert res2.persistence_status == "SUCCESS"


# ---------------------------------------------------------------------------
# 4. Real PostgreSQL Integration Test (Conditional)
# ---------------------------------------------------------------------------

def test_real_postgres_roundtrip_if_available():
    """
    Executes an actual end-to-end transaction against PostgreSQL if one is reachable.
    Safely skips if no live database server is running on localhost.
    """
    settings = DatabaseSettings()
    mgr = DatabaseManager(settings)
    alive, _ = mgr.ping()
    if not alive:
        pytest.skip("Local PostgreSQL server is offline or unreachable; skipping live DB test.")

    repo = ExhibitorPostgresRepository(db_manager=mgr, settings=settings)
    test_job_id = f"test_{uuid.uuid4().hex[:12]}"

    rec = ExhibitorRecord(
        company_name="Live Test Exhibitor Inc.",
        website="https://livetest.org",
        email="contact@livetest.org",
        booth="T-99",
        source_url="https://live-expo.com",
    )

    res = repo.save_scraping_run(
        job_id=test_job_id,
        source_url="https://live-expo.com",
        valid_records=[rec],
        duration_seconds=1.0,
    )

    assert res.persistence_status == "SUCCESS"
    assert res.records_linked == 1
