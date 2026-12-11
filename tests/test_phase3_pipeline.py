"""
tests/test_phase3_pipeline.py
Comprehensive Phase 3 Integration Tests covering:
1. Identity promotion: Exhibitors discovered without websites, then with websites in subsequent runs.
2. Master UUID stability: Preserving the same stable UUID across scraping jobs.
3. Validation partitioning: Separation of valid vs. rejected records with audit reasons.
4. Scraper persistence integration: Universal scraper boundary persistence.
5. FastAPI Web UI Excel download endpoint verification.
"""

from datetime import datetime, timezone
import asyncio
import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.agents.universal_scraper import scrape
from app.db.config import DatabaseSettings, FailurePolicy
from app.db.connection import DatabaseManager
from app.db.repository import (
    ExhibitorPostgresRepository,
    PersistenceResult,
    compute_identity_hash,
)
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.ui.server import JOB_STORE


# ---------------------------------------------------------------------------
# 1. Identity Promotion & Stability Tests
# ---------------------------------------------------------------------------

def test_identity_promotion_when_website_becomes_available():
    """
    Verifies Requirement 1:
    - Exhibitor first discovered without a website.
    - Subsequent run discovers the same exhibitor with an official website.
    - Prevents duplicate master records and preserves the stable exhibitor UUID.
    """
    db_mgr = MagicMock(spec=DatabaseManager)
    conn = MagicMock()
    cur = MagicMock()
    db_mgr.connection.return_value.__enter__.return_value = conn
    conn.transaction.return_value.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur

    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=DatabaseSettings(enabled=True))

    company_name = "Zenith Dynamics Pvt. Ltd."
    stable_uuid = str(uuid.uuid4())
    initial_hash_no_website = compute_identity_hash(company_name, website=None)
    new_hash_with_website = compute_identity_hash(company_name, website="https://zenithdynamics.com")

    assert initial_hash_no_website != new_hash_with_website

    # Simulate database state: Existing record in master table had NO website
    cur.fetchall.side_effect = [
        # Query 1: lookup by identity_hash (not found because new hash includes domain)
        [],
        # Query 2: lookup by normalized_company_name (found existing record without website!)
        [
            {
                "id": stable_uuid,
                "identity_hash": initial_hash_no_website,
                "normalized_company_name": "zenith dynamics pvt ltd",
                "normalized_website": None,
                "website": None,
            }
        ],
    ]
    cur.fetchone.return_value = {"id": stable_uuid, "identity_hash": new_hash_with_website}

    # Run 2: Same company discovered with website
    rec_with_website = ExhibitorRecord(
        company_name=company_name,
        website="https://zenithdynamics.com",
        source_url="https://tradeshow2.com",
    )

    res = repo.save_scraping_run(
        job_id="job_run_2",
        source_url="https://tradeshow2.com",
        valid_records=[rec_with_website],
    )

    assert res.persistence_status == "SUCCESS"
    assert res.records_updated == 1
    assert res.records_inserted == 0
    assert res.records_linked == 1

    # Verify that the existing record was promoted in SQL
    update_executed = any(
        "UPDATE exhibitor_scraper.exhibitors" in str(c) and "identity_hash = %s" in str(c)
        for c in cur.execute.call_args_list
    )
    assert update_executed, "Must execute identity promotion UPDATE query"


def test_identity_association_when_subsequent_run_lacks_website():
    """
    Verifies that when a master exhibitor already has a website on record,
    a subsequent directory that omits the website still links to the same master record.
    """
    db_mgr = MagicMock(spec=DatabaseManager)
    conn = MagicMock()
    cur = MagicMock()
    db_mgr.connection.return_value.__enter__.return_value = conn
    conn.transaction.return_value.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur

    repo = ExhibitorPostgresRepository(db_manager=db_mgr, settings=DatabaseSettings(enabled=True))

    company_name = "Global Marine Engineering"
    stable_uuid = str(uuid.uuid4())
    existing_hash_with_website = compute_identity_hash(company_name, website="https://globalmarine.com")

    # Simulate database: Master already has this company with a website
    cur.fetchall.side_effect = [
        # Query 1: lookup by hash_no_website -> not found
        [],
        # Query 2: lookup by normalized_company_name -> found existing record WITH website!
        [
            {
                "id": stable_uuid,
                "identity_hash": existing_hash_with_website,
                "normalized_company_name": "global marine engineering",
                "normalized_website": "globalmarine.com",
                "website": "https://globalmarine.com",
            }
        ],
    ]
    cur.fetchone.return_value = {"id": stable_uuid, "identity_hash": existing_hash_with_website}

    # Incoming record lacks website
    rec_no_website = ExhibitorRecord(
        company_name=company_name,
        website=None,
        source_url="https://tradeshow3.com",
    )

    res = repo.save_scraping_run(
        job_id="job_run_3",
        source_url="https://tradeshow3.com",
        valid_records=[rec_no_website],
    )

    assert res.persistence_status == "SUCCESS"
    assert res.records_updated == 1
    assert res.records_inserted == 0
    assert res.records_linked == 1


# ---------------------------------------------------------------------------
# 2. Validation & Rejected Records Partitioning
# ---------------------------------------------------------------------------

def test_workflow_coordinator_phase4_partitions_rejected_records():
    """
    Verifies that WorkflowCoordinator separates valid records from rejected ones,
    normalizes all fields, and records rejection issues for database auditing.
    """
    from app.agents.workflow_coordinator import WorkflowCoordinator

    coordinator = WorkflowCoordinator(
        url="https://example.com/exhibitors",
        budget=ScrapeBudget(max_records=10),
    )

    dummy_result = ScrapeResult(
        source_url="https://example.com/exhibitors",
        started_at=datetime.now(timezone.utc),
    )

    # Inject mock reconciled records: one valid, two invalid
    valid_record = ExhibitorRecord(
        company_name="Valid BioTech Corp",
        booth="B-101",
        website="https://validbiotech.com",
        source_url="https://example.com/exhibitors",
    )
    invalid_empty_name = ExhibitorRecord(
        company_name="",
        source_url="https://example.com/exhibitors",
    )
    invalid_placeholder_name = ExhibitorRecord(
        company_name="N/A",
        source_url="https://example.com/exhibitors",
    )

    coordinator.static_records = []
    coordinator.api_records = []
    coordinator.browser_records = []

    # Mock reconciliation engine to return our 3 test records
    with patch("app.extraction.reconciliation.ReconciliationEngine.reconcile_sources") as mock_rec:
        mock_rec.return_value = [
            MagicMock(record=MagicMock(to_legacy_record=lambda: valid_record)),
            MagicMock(record=MagicMock(to_legacy_record=lambda: invalid_empty_name)),
            MagicMock(record=MagicMock(to_legacy_record=lambda: invalid_placeholder_name)),
        ]

        coordinator._run_phase_4(dummy_result, profile=None, expected_total=3)

    assert len(dummy_result.records) == 1
    assert dummy_result.records[0].company_name == "Valid BioTech Corp"

    assert len(dummy_result.rejected_records) == 2
    rejected_reasons = [r["rejection_reasons"] for r in dummy_result.rejected_records]
    assert any("empty company_name" in str(reasons).lower() for reasons in rejected_reasons)
    assert any("generic/placeholder" in str(reasons).lower() for reasons in rejected_reasons)


# ---------------------------------------------------------------------------
# 3. Scrape Orchestration & Database Integration
# ---------------------------------------------------------------------------

def test_scrape_orchestration_persists_to_postgres():
    """
    Verifies that calling scrape() attaches job_id and persistence metadata to ScrapeResult.
    """
    with patch("app.agents.workflow_coordinator.WorkflowCoordinator.run") as mock_run:
        mock_result = ScrapeResult(
            source_url="https://test-expo.com",
            success=True,
            records=[
                ExhibitorRecord(company_name="Live Enterprise", source_url="https://test-expo.com")
            ],
            started_at=datetime.now(timezone.utc),
        )
        mock_run.return_value = mock_result

        with patch("app.db.repository.ExhibitorPostgresRepository.persist_scrape_result") as mock_persist:
            mock_persist.return_value = PersistenceResult(
                job_id="job_live_01",
                total_extracted=1,
                records_inserted=1,
                records_linked=1,
                persistence_status="SUCCESS",
            )

            res = scrape("https://test-expo.com", job_id="job_live_01")

            assert res.job_id == "job_live_01"
            assert res.db_status == "SUCCESS"
            assert res.db_saved_count == 1
            mock_persist.assert_called_once()


# ---------------------------------------------------------------------------
# 4. FastAPI Server Excel Download Endpoint
# ---------------------------------------------------------------------------

def test_fastapi_download_excel_endpoint():
    """
    Verifies that /api/download/excel returns genuine Excel bytes for a completed job.
    """
    from app.ui.server import download_excel

    test_job_id = "job_test_excel_download"

    JOB_STORE[test_job_id] = {
        "job_id": test_job_id,
        "domain_slug": "test_expo_com",
        "records": [
            {
                "company_name": "Excel Download Corp",
                "website": "https://downloadcorp.com",
                "source_url": "https://test-expo.com",
                "email": "info@downloadcorp.com",
                "phone": "+1-800-555-0100",
                "booth": "Stall 10",
                "hall": "Hall 1",
            }
        ],
    }

    response = download_excel(job_id=test_job_id)
    assert response.status_code == 200
    assert response.media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert 'attachment; filename="exhibitors_test_expo_com_' in response.headers["Content-Disposition"]
    assert len(response.body) > 500
    assert response.body[:2] == b"PK"


def test_fastapi_download_excel_not_found():
    """Verifies that downloading a non-existent or expired job returns 404."""
    from fastapi import HTTPException
    from app.ui.server import download_excel

    with pytest.raises(HTTPException) as exc_info:
        download_excel(job_id="non_existent_job_123")
    assert exc_info.value.status_code == 404
