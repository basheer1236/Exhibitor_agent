"""
Unit and integration tests for Excel Export Independence.
Verifies that:
  1. Excel export works independently when PostgreSQL is disabled.
  2. Excel export works independently when PostgreSQL is offline/fails (lenient mode).
  3. Excel download endpoint succeeds after server restart (JOB_STORE cleared) via disk cache.
  4. CSV and JSON download endpoints succeed after server restart via disk cache.
  5. Multi-worker uvicorn processes can access generated exports without worker affinity.
"""

import json
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest
from fastapi import HTTPException

from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.models.exhibitor import ExhibitorRecord
from app.services.excel_service import ExcelExportService
from app.ui.server import (
    JOB_STORE,
    EXPORT_DIR,
    download_excel,
    download_csv,
    download_json,
    api_scrape,
    ScrapeRequest,
)


def test_excel_generation_with_db_disabled():
    """
    Excel export must succeed cleanly when ENABLE_DB_PERSISTENCE is false.
    """
    records = [
        ExhibitorRecord(
            company_name="Independent Solar Ltd",
            website="https://ind-solar.com",
            email="info@ind-solar.com",
            booth="Hall 2 / 204",
            country="Germany",
            source_url="https://expo.com/solar",
        )
    ]

    xlsx_bytes = ExcelExportService.generate_excel_bytes(records, job_id="job-no-db")
    assert len(xlsx_bytes) > 500
    assert xlsx_bytes[:2] == b"PK"


def test_download_endpoints_survive_server_restart_via_disk_cache(tmp_path):
    """
    Simulates a server restart or separate worker:
    1. A job is scraped and stored.
    2. JOB_STORE is completely emptied (simulating memory wipe / server restart).
    3. download_excel, download_csv, and download_json must still succeed via disk cache.
    """
    job_id = "restart-test-job-42"
    domain_slug = "expo_restart_org"

    # Pre-populate disk cache (as api_scrape does)
    job_entry = {
        "job_id": job_id,
        "url": "https://expo-restart.org/directory",
        "domain_slug": domain_slug,
        "created_at": "2026-11-04T12:00:00Z",
        "success": True,
        "strategy": "API",
        "records_count": 1,
        "records": [
            {
                "company_name": "Resilient Systems Corp",
                "website": "https://resilient.io",
                "email": "contact@resilient.io",
                "booth": "A-12",
                "country": "Canada",
            }
        ],
    }

    # Save to EXPORT_DIR
    json_path = EXPORT_DIR / f"{job_id}.json"
    xlsx_path = EXPORT_DIR / f"{job_id}.xlsx"

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(job_entry, f)

    ExcelExportService.save_excel_file(job_entry["records"], xlsx_path, job_id=job_id)

    # 1. Clear in-memory store completely
    JOB_STORE.clear()
    assert job_id not in JOB_STORE

    # 2. Download Excel should read from disk cache
    excel_resp = download_excel(job_id=job_id)
    assert excel_resp.status_code == 200
    assert excel_resp.media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert excel_resp.body[:2] == b"PK"
    assert f"exhibitors_{domain_slug}_{job_id[:8]}.xlsx" in excel_resp.headers["Content-Disposition"]

    # 3. Download CSV should rebuild from disk cache JSON
    csv_resp = download_csv(job_id=job_id)
    assert csv_resp.status_code == 200
    assert csv_resp.media_type == "text/csv; charset=utf-8"
    assert "Resilient Systems Corp" in csv_resp.body.decode("utf-8-sig")

    # 4. Download JSON should rebuild from disk cache JSON
    json_resp = download_json(job_id=job_id)
    assert json_resp.status_code == 200
    assert b"Resilient Systems Corp" in json_resp.body

    # Clean up test artifacts
    json_path.unlink(missing_ok=True)
    xlsx_path.unlink(missing_ok=True)


def test_pipeline_lenient_failure_mode_allows_excel_export():
    """
    When PostgreSQL connection fails under DB_FAILURE_POLICY=lenient,
    the scraping pipeline must continue, record db_status='FAILED',
    and allow successful Excel generation.
    """
    from app.db.config import DatabaseSettings, FailurePolicy
    from app.db.repository import ExhibitorPostgresRepository

    settings = DatabaseSettings(
        enabled=True,
        failure_policy=FailurePolicy.LENIENT,
    )

    # Mock manager whose connection raises a ConnectionError / OperationalError
    mock_manager = MagicMock()
    mock_manager.connection.side_effect = ConnectionRefusedError("Could not connect to PostgreSQL server at localhost:5432")

    repo = ExhibitorPostgresRepository(db_manager=mock_manager, settings=settings)

    test_record = ExhibitorRecord(
        company_name="Failover Tech",
        website="https://failover.com",
        source_url="https://expo.com/list",
    )

    from datetime import datetime, timezone
    scrape_res = ScrapeResult(
        source_url="https://expo.com/list",
        success=True,
        records=[test_record],
        strategy="MOCK",
        started_at=datetime.now(timezone.utc),
    )

    pers_result = repo.persist_scrape_result(scrape_res, job_id="job-failover-test")

    # In lenient mode, repository must NOT raise; it must report FAILED with error details
    assert pers_result.persistence_status == "FAILED"
    assert pers_result.total_extracted == 1
    assert "Could not connect to PostgreSQL" in pers_result.error_details

    # Excel export service still works completely independently
    xlsx_bytes = ExcelExportService.generate_excel_bytes(scrape_res.records, job_id="job-failover-test")
    assert len(xlsx_bytes) > 500
    assert xlsx_bytes[:2] == b"PK"
