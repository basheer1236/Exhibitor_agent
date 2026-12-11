"""
Comprehensive regression tests for Agent 1 Production Engineering Remediation (Stages A-G).
"""
from __future__ import annotations

import concurrent.futures
import os
import sys
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, Response

from app.core.contracts import AdaptiveExhibitorRecord, EvidenceTier, FieldProvenance
from app.core.progress import ProgressTracker
from app.db.config import DatabaseSettings, FailurePolicy
from app.db.repository import ExhibitorPostgresRepository, to_db_job_uuid
from app.extraction.reconciliation import ReconciliationEngine
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_result import ScrapeResult
import app.ui.server as srv


def _adap(
    name: str,
    source_url: str,
    tier: EvidenceTier = EvidenceTier.TIER_3_CONTAINER_DOM,
    method: str = "DOM_TABLE_ROW",
    booth: str | None = None,
    hall: str | None = None,
    exhibitor_id: str | None = None,
    detail_url: str | None = None,
) -> AdaptiveExhibitorRecord:
    def fp(v):
        return FieldProvenance(value=v, evidence_tier=tier, extraction_method=method, source_url=source_url) if v is not None else None

    return AdaptiveExhibitorRecord(
        company_name=fp(name),
        booth=fp(booth),
        hall=fp(hall),
        exhibitor_id=exhibitor_id,
        detail_url=detail_url,
        source_url=source_url,
    )


# ---------------------------------------------------------------------------
# Stage A: Indexed O(N) Reconciliation Correctness & Scale
# ---------------------------------------------------------------------------

class TestStageAReconciliationScalabilityAndCorrectness:
    def test_indexed_reconciliation_preserves_conflicts_multi_booths_and_namespaces(self):
        api = [
            _adap("Apex Tools", "https://api.example.com/v1", EvidenceTier.TIER_1_VERIFIED_API, "API_COLLECTION", booth="101", hall="Hall 1", exhibitor_id="EX-1"),
            _adap("Apex Tools", "https://api.example.com/v1", EvidenceTier.TIER_1_VERIFIED_API, "API_COLLECTION", booth="102", hall="Hall 1", exhibitor_id="EX-2"),
            _adap("Beta Corp", "https://other-expo.example.org/v1", EvidenceTier.TIER_1_VERIFIED_API, "API_COLLECTION", booth="201", exhibitor_id="EX-1"),
        ]
        dom = [
            _adap("Apex Tools", "https://api.example.com/v1", booth="101", hall="Hall 1", exhibitor_id="EX-1", detail_url="https://api.example.com/apex-1"),
            _adap("Gamma Labs", "https://api.example.com/v1", booth="301", hall="Hall 2"),
            _adap("Gamma Labs", "https://api.example.com/v1", booth="301", hall="Hall 2"),
        ]
        eng = ReconciliationEngine()
        groups = eng.reconcile_sources(api, dom)
        assert len(groups) == 4  # Apex EX-1 (merged), Apex EX-2, Beta (diff namespace), Gamma (merged)
        assert eng.last_reconciliation_stats["key_computations"] <= len(api) + len(dom) + 4

    def test_reconciliation_scales_linearly_at_1000_records(self):
        records = [
            _adap(f"Company {i} Inc", "https://expo.example.com/list", booth=f"B-{i}", hall=f"Hall {i % 5}")
            for i in range(1000)
        ]
        eng = ReconciliationEngine()
        t0 = time.perf_counter()
        groups = eng.reconcile_sources([], records, submitted_url="https://expo.example.com/list")
        elapsed = time.perf_counter() - t0
        assert len(groups) == 1000
        assert eng.last_reconciliation_stats["key_computations"] == 1000
        assert elapsed < 3.0


# ---------------------------------------------------------------------------
# Stage B: PostgreSQL Persistence, UUID Mapping, Hydration & Collision Safety
# ---------------------------------------------------------------------------

class TestStageBPersistenceAndHydration:
    def test_to_db_job_uuid_preserves_valid_uuids_and_maps_custom_ids_deterministically(self):
        raw_uuid = "a22e258a61e14f179c9f894e3493806a"
        assert to_db_job_uuid(raw_uuid) == str(uuid.UUID(raw_uuid))
        mapped1 = to_db_job_uuid("my-custom-job-1")
        mapped2 = to_db_job_uuid("my-custom-job-1")
        assert mapped1 == mapped2
        assert uuid.UUID(mapped1).version == 5
        assert mapped1 != to_db_job_uuid("my-custom-job-2")

    def test_get_job_details_hydrates_job_exhibitors_and_rejected_records(self):
        mock_cur = MagicMock()
        job_uuid = to_db_job_uuid("custom-hydration-job")
        ex_uuid = str(uuid.uuid4())
        mock_cur.fetchone.return_value = {
            "id": job_uuid,
            "source_url": "https://expo.example.com/list",
            "final_url": "https://expo.example.com/list",
            "strategy": "HTML_TABLE",
            "success": True,
            "total_extracted": 2,
            "records_saved": 1,
            "records_rejected": 1,
            "pages_scraped": 1,
            "requests_made": 1,
            "duplicates_removed": 0,
            "duration_seconds": 1.5,
            "quality_status": "COMPLETE",
            "quality_score": 0.9,
            "errors": [],
            "observability": {"external_job_id": "custom-hydration-job"},
            "created_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:00:02Z",
        }
        mock_cur.fetchall.side_effect = [
            [
                {
                    "exhibitor_id": ex_uuid,
                    "company_name": "Acme Robotics Inc.",
                    "description": "Industrial robotics",
                    "website": "https://acme.example.com",
                    "email": "info@acme.example.com",
                    "emails": ["info@acme.example.com"],
                    "phone": None,
                    "phones": [],
                    "address": None,
                    "country": "USA",
                    "city": "Austin",
                    "state": "TX",
                    "booth": "B-12",
                    "hall": "Hall 1",
                    "category": [],
                    "products": [],
                    "detail_url": "https://expo.example.com/acme",
                    "source_url": "https://expo.example.com/list",
                    "confidence": 0.95,
                }
            ],
            [
                {
                    "company_name": "Nav Link",
                    "raw_record": {"company_name": "Nav Link"},
                    "rejection_reasons": ["Navigation link"],
                }
            ],
        ]
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        mock_mgr = MagicMock()
        mock_mgr.connection.return_value.__enter__.return_value = mock_conn

        repo = ExhibitorPostgresRepository(db_manager=mock_mgr, settings=DatabaseSettings(enabled=True))
        hydrated = repo.get_job_details("custom-hydration-job")
        assert hydrated is not None
        assert hydrated["job_id"] == "custom-hydration-job"
        assert hydrated["db_job_id"] == job_uuid
        assert hydrated["records_count"] == 1
        assert len(hydrated["records"][0]) == 19
        assert hydrated["records"][0]["booth"] == "B-12"
        assert len(hydrated["rejected_records"]) == 1

    def test_rejected_records_insertion_deletes_prior_rows_for_idempotent_retry(self):
        mock_cur = MagicMock()
        repo = ExhibitorPostgresRepository(db_manager=MagicMock(), settings=DatabaseSettings(enabled=True))
        rej = [
            {"company_name": "Dup", "raw_record": {"company_name": "Dup"}, "rejection_reasons": ["r1"]},
            {"company_name": "Dup", "raw_record": {"company_name": "Dup"}, "rejection_reasons": ["r1"]},
            {"company_name": "Other", "raw_record": {"company_name": "Other"}, "rejection_reasons": ["r2"]},
        ]
        cnt = repo._insert_rejected_records(mock_cur, str(uuid.uuid4()), rej)
        assert cnt == 2
        first_sql = mock_cur.execute.call_args_list[0][0][0]
        assert "DELETE FROM exhibitor_scraper.rejected_exhibitors WHERE job_id = %s" in first_sql

    def test_identity_hash_promotion_skips_when_target_hash_owned_by_conflicting_company(self):
        from app.db.repository import compute_identity_hash

        mock_cur = MagicMock()
        existing_uuid_1 = str(uuid.uuid4())
        existing_uuid_2 = str(uuid.uuid4())
        target_hash = compute_identity_hash("Acme Inc", website="https://shared.example.com", country="USA")

        # Case 1: target_hash already owned in Query 1 -> skips UPDATE promotion entirely
        mock_cur.fetchall.side_effect = [
            [{"identity_hash": target_hash, "id": existing_uuid_2, "normalized_company_name": "other co", "normalized_website": "https://shared.example.com"}],
            [],
        ]
        mock_cur.fetchone.side_effect = [{"id": existing_uuid_2}]
        repo = ExhibitorPostgresRepository(db_manager=MagicMock(), settings=DatabaseSettings(enabled=True))
        rec = ExhibitorRecord(
            company_name="Acme Inc",
            website="https://shared.example.com",
            country="USA",
            source_url="https://expo.example.com",
        )
        repo._upsert_exhibitors(mock_cur, str(uuid.uuid4()), [rec])
        executed_sqls = " ".join(c[0][0] for c in mock_cur.execute.call_args_list)
        assert "UPDATE exhibitor_scraper.exhibitors" not in executed_sqls

        # Case 2: concurrent claim during UPDATE -> NOT EXISTS prevents UniqueViolation (fetchone returns None)
        mock_cur2 = MagicMock()
        mock_cur2.fetchall.side_effect = [
            [],
            [{"id": existing_uuid_1, "identity_hash": "old_hash", "normalized_company_name": "Acme Inc", "normalized_website": None, "website": None, "country": "USA"}],
        ]
        mock_cur2.fetchone.side_effect = [None, {"id": existing_uuid_2}]
        ins2, upd2, _ = repo._upsert_exhibitors(mock_cur2, str(uuid.uuid4()), [rec])
        assert upd2 == 0
        assert ins2 == 1


# ---------------------------------------------------------------------------
# Stage C: Concurrent Job Safety & Atomic Reservation
# ---------------------------------------------------------------------------

class TestStageCConcurrentJobManagement:
    def test_atomic_try_reserve_allows_exactly_one_winner_across_12_threads(self):
        tracker = ProgressTracker()
        results = []

        def attempt(_):
            return tracker.try_reserve("https://expo.example.com", job_id="race-job-id")

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(attempt, range(12)))

        assert sum(1 for r in results if r is True) == 1
        assert sum(1 for r in results if r is False) == 11

    def test_api_scrape_rejects_duplicate_active_custom_job_id_with_409(self):
        srv.progress_tracker.try_reserve("https://expo.example.com", job_id="dup_api_job_1")
        try:
            with patch("app.guardrails.url.validate_url", side_effect=lambda u: u):
                with pytest.raises(HTTPException) as exc:
                    srv.api_scrape(srv.ScrapeRequest(url="https://expo.example.com", job_id="dup_api_job_1"))
                assert exc.value.status_code == 409
        finally:
            srv.progress_tracker.release_reservation("dup_api_job_1")

    def test_concurrent_distinct_jobs_isolated_across_job_store(self):
        def fake_scrape(url, budget=None, job_id=None):
            return ScrapeResult(
                job_id=job_id,
                source_url=url,
                final_url=url,
                success=True,
                records=[ExhibitorRecord(company_name=f"Comp {job_id}", source_url=url)],
                started_at="2026-01-01T00:00:00Z",
            )

        def run_one(idx: int):
            jid = f"conc_store_{idx:03d}"
            return srv.api_scrape(srv.ScrapeRequest(url=f"https://expo{idx}.example.com", job_id=jid))

        with patch("app.guardrails.url.validate_url", side_effect=lambda u: u), \
             patch.object(srv, "scrape", new=fake_scrape):
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                outs = list(pool.map(run_one, range(5)))

        assert len(outs) == 5
        for idx, out in enumerate(outs):
            jid = f"conc_store_{idx:03d}"
            assert out["job_id"] == jid
            assert srv.get_job(jid)["records"][0]["company_name"] == f"Comp {jid}"


# ---------------------------------------------------------------------------
# Stage D: Health & Readiness Endpoints
# ---------------------------------------------------------------------------

class TestStageDHealthAndReadinessEndpoints:
    def test_health_and_readyz_when_db_disabled(self):
        h = srv.health_check()
        assert h["status"] == "ok"
        assert h["worker_mode"] == "single-worker"

        with patch("app.db.isolation.DatabaseIsolationGuard.is_persistence_enabled", return_value=False):
            resp = Response()
            r = srv.readiness_check(resp)
            assert r["status"] == "ready"
            assert r["database"] == "disabled"
            assert resp.status_code is None or resp.status_code == 200

    def test_readyz_returns_503_when_enabled_db_unreachable(self):
        mock_mgr = MagicMock()
        mock_mgr.ping.return_value = (False, "connection refused")
        with patch("app.db.isolation.DatabaseIsolationGuard.is_persistence_enabled", return_value=True), \
             patch("app.db.connection.get_db_manager", return_value=mock_mgr):
            resp = Response()
            r = srv.readiness_check(resp)
            assert r["status"] == "not_ready"
            assert r["database"] == "unavailable"
            assert resp.status_code == 503


# ---------------------------------------------------------------------------
# Stage F: Agent 2 Downstream Integration Compatibility
# ---------------------------------------------------------------------------

class TestStageFAgent2IntegrationContract:
    def test_agent2_exhibitor_reader_consumes_agent1_hydrated_row(self):
        import importlib.util

        agent2_contracts_path = r"C:\Users\RDGCC\website-intelligence-agent\app\core\contracts.py"
        if not os.path.isfile(agent2_contracts_path):
            pytest.skip("Agent 2 contracts.py not present")
        spec = importlib.util.spec_from_file_location("agent2_core_contracts", agent2_contracts_path)
        assert spec and spec.loader
        a2_contracts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(a2_contracts)
        # Construct Agent 2 ExhibitorReadModel directly from Agent 1 DB row structure
        row_from_agent1_db = {
            "id": str(uuid.uuid4()),
            "company_name": "Apex Robotics Inc.",
            "normalized_company_name": "apex robotics inc.",
            "website": "https://apexrobotics.example.com",
            "normalized_website": "https://apexrobotics.example.com",
            "country": "United States",
            "city": "Austin",
            "state": "TX",
            "description": "Industrial automation",
            "booth": "A-101",
            "hall": "Hall 1",
            "detail_url": "https://expo.example.com/apex",
            "source_job_ids": [to_db_job_uuid("custom-job-99")],
        }
        model = a2_contracts.ExhibitorReadModel(**row_from_agent1_db)
        assert model.has_website is True
        assert model.target_url == "https://apexrobotics.example.com"
        assert model.company_name == "Apex Robotics Inc."


# ---------------------------------------------------------------------------
# Stage G: Isolated Staging PostgreSQL Gate
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    os.getenv("ALLOW_DOCKER_TEST_DB", "false").lower() not in ("true", "1")
    or os.getenv("ENABLE_DB_PERSISTENCE", "false").lower() not in ("true", "1"),
    reason="Isolated staging PostgreSQL container not active (ALLOW_DOCKER_TEST_DB/ENABLE_DB_PERSISTENCE unset).",
)
def test_isolated_staging_postgres_full_lifecycle():
    repo = ExhibitorPostgresRepository()
    job_id = f"staging-{uuid.uuid4().hex[:8]}"
    res = ScrapeResult(
        job_id=job_id,
        source_url="https://staging-expo.example.com",
        final_url="https://staging-expo.example.com",
        success=True,
        records=[ExhibitorRecord(company_name="Staging Co Ltd", website="https://stagingco.example.com", source_url="https://staging-expo.example.com")],
        started_at="2026-01-01T00:00:00Z",
    )
    p1 = repo.persist_scrape_result(res, job_id=job_id, rejected_records=[{"company_name": "Nav", "rejection_reasons": ["nav"]}])
    assert p1.persistence_status == "SUCCESS"
    hydrated = repo.get_job_details(job_id)
    assert hydrated is not None
    assert hydrated["job_id"] == job_id
    assert len(hydrated["records"]) == 1
