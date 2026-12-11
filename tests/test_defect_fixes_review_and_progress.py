"""
Regression tests for:
- Defect 1: Mixed REVIEW + REJECT classification priority (all 8 combinations).
- Defect 2: Job-scoped thread-safe ProgressTracker & concurrent scraping isolation.
"""

import threading
import time
from datetime import datetime, timezone
from unittest.mock import patch

from app.agents.workflow_coordinator import ArbitrationDecision, WorkflowCoordinator, legacy_to_adaptive
from app.core.contracts import EvidenceTier
from app.core.diagnostics import FailureCategory
from app.core.progress import ProgressTracker, progress_tracker
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.ui.server import ScrapeRequest, api_scrape, get_scrape_progress


def _run_phase4_matrix(records: list[ExhibitorRecord]):
    coord = WorkflowCoordinator("https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    coord.static_strategy = "HTML"
    coord.static_records = [
        legacy_to_adaptive(r, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM)
        for r in records
    ]
    with (
        patch.object(coord, "_run_phase_1", return_value=(None, [], False, False, None)),
        patch.object(coord, "_run_phase_2", return_value=False),
        patch.object(coord.arbiter, "evaluate", return_value=(ArbitrationDecision.RECONCILIATION_READY, "ok")),
    ):
        return coord.run()


# ==============================================================================
# Defect 1 — All 8 Classification Combinations
# ==============================================================================


def test_defect1_all_8_classification_combinations():
    keep_rec = ExhibitorRecord(company_name="Alpha Optics Corp", booth="A-10", source_url="https://example.com")
    review_rec = ExhibitorRecord(company_name="Beta Uncertain", source_url="https://example.com")
    reject_rec = ExhibitorRecord(company_name="Privacy Policy", source_url="https://example.com")

    # 1. REVIEW only
    r1 = _run_phase4_matrix([review_rec])
    assert r1.success is False
    assert r1.observability["stage_diagnostics"]["primary_failure_category"] == FailureCategory.CLASSIFICATION_UNCERTAINTY.value
    assert "require manual review" in r1.fallback_reason.lower()

    # 2. REVIEW + REJECT (must report CLASSIFICATION_UNCERTAINTY, NOT ALL_CANDIDATES_REJECTED)
    r2 = _run_phase4_matrix([review_rec, reject_rec])
    assert r2.success is False
    assert len(r2.observability["review_records"]) == 1
    assert len(r2.rejected_records) == 1
    assert r2.observability["stage_diagnostics"]["primary_failure_category"] == FailureCategory.CLASSIFICATION_UNCERTAINTY.value
    assert "require manual review" in r2.fallback_reason.lower()

    # 3. REJECT only
    r3 = _run_phase4_matrix([reject_rec])
    assert r3.success is False
    assert r3.observability["stage_diagnostics"]["primary_failure_category"] == FailureCategory.ALL_CANDIDATES_REJECTED.value

    # 4. KEEP only
    r4 = _run_phase4_matrix([keep_rec])
    assert r4.success is True
    assert [r.company_name for r in r4.records] == ["Alpha Optics Corp"]

    # 5. KEEP + REVIEW
    r5 = _run_phase4_matrix([keep_rec, review_rec])
    assert r5.success is True
    assert [r.company_name for r in r5.records] == ["Alpha Optics Corp"]
    assert len(r5.observability["review_records"]) == 1

    # 6. KEEP + REJECT
    r6 = _run_phase4_matrix([keep_rec, reject_rec])
    assert r6.success is True
    assert [r.company_name for r in r6.records] == ["Alpha Optics Corp"]
    assert len(r6.rejected_records) == 1

    # 7. KEEP + REVIEW + REJECT
    r7 = _run_phase4_matrix([keep_rec, review_rec, reject_rec])
    assert r7.success is True
    assert [r.company_name for r in r7.records] == ["Alpha Optics Corp"]
    assert len(r7.observability["review_records"]) == 1
    assert len(r7.rejected_records) == 1

    # 8. Zero candidates
    r8 = _run_phase4_matrix([])
    assert r8.success is False
    assert r8.observability["stage_diagnostics"]["primary_failure_category"] == FailureCategory.NO_EXHIBITOR_DIRECTORY_DETECTED.value


# ==============================================================================
# Defect 2 — Job-Scoped Thread-Safe ProgressTracker & Concurrency
# ==============================================================================


def test_defect2_two_concurrent_jobs_isolated_progress():
    tracker = ProgressTracker()
    errors = []

    def worker(job_id: str, url: str, phase: str, pct: int, recs: int, delay: float):
        try:
            tracker.start(url, job_id=job_id)
            time.sleep(delay)
            tracker.update(
                phase=phase,
                message=f"Working on {job_id}",
                percent=pct,
                records_found=recs,
                job_id=job_id,
            )
            time.sleep(delay)
            st = tracker.get_status(job_id=job_id)
            assert st["job_id"] == job_id
            assert st["phase"] == phase
            assert st["percent"] == pct
            assert st["records_found"] == recs
            assert st["message"] == f"Working on {job_id}"
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("job-a", "https://a.example.com", "EXTRACTION", 35, 12, 0.03))
    t2 = threading.Thread(target=worker, args=("job-b", "https://b.example.com", "API", 75, 88, 0.01))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors


def test_defect2_five_concurrent_jobs_with_completion_failure_and_active_reads():
    tracker = ProgressTracker()
    errors = []
    barrier = threading.Barrier(5)

    def run_job(idx: int):
        jid = f"job-{idx}"
        try:
            tracker.start(f"https://site-{idx}.example.com", job_id=jid)
            barrier.wait(timeout=5)
            for step in range(1, 4):
                tracker.update(
                    phase=f"PHASE_{idx}",
                    message=f"Job {idx} step {step}",
                    percent=idx * 10 + step * 5,
                    records_found=idx * 100 + step,
                    job_id=jid,
                )
                st = tracker.get_status(job_id=jid)
                assert st["phase"] == f"PHASE_{idx}"
                assert st["records_found"] == idx * 100 + step
                time.sleep(0.005)
            if idx == 1:
                tracker.complete(103, job_id=jid)
            elif idx == 2:
                tracker.update(phase="ERROR", message="Job 2 failed", percent=0, job_id=jid)
        except Exception as exc:
            errors.append((jid, exc))

    threads = [threading.Thread(target=run_job, args=(i,)) for i in range(1, 6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert tracker.get_status("job-1")["phase"] == "COMPLETE"
    assert tracker.get_status("job-1")["active"] is False
    assert tracker.get_status("job-1")["percent"] == 100
    assert tracker.get_status("job-2")["phase"] == "ERROR"
    assert tracker.get_status("job-2")["active"] is False
    for idx in (3, 4, 5):
        st = tracker.get_status(f"job-{idx}")
        assert st["active"] is True
        assert st["phase"] == f"PHASE_{idx}"
        assert st["percent"] == idx * 10 + 15
        assert st["records_found"] == idx * 100 + 3


def test_defect2_api_scrape_and_progress_endpoint_concurrent_isolation():
    def fake_scrape(url, budget=None, job_id=None, **kwargs):
        if "alpha" in url:
            progress_tracker.update(phase="EXTRACTION", message="Alpha running", percent=40, records_found=3, job_id=job_id)
            time.sleep(0.04)
            recs = [ExhibitorRecord(company_name=f"Alpha {i}", booth=f"A-{i}", source_url=url) for i in range(3)]
        else:
            progress_tracker.update(phase="API", message="Beta running", percent=70, records_found=5, job_id=job_id)
            recs = [ExhibitorRecord(company_name=f"Beta {i}", booth=f"B-{i}", source_url=url) for i in range(5)]
        return ScrapeResult(
            job_id=job_id,
            source_url=url,
            final_url=url,
            success=True,
            records=recs,
            started_at=datetime.now(timezone.utc),
        )

    results = {}
    with patch("app.ui.server.scrape", side_effect=fake_scrape):
        def call_api(key: str, url: str):
            results[key] = api_scrape(ScrapeRequest(url=url))

        t1 = threading.Thread(target=call_api, args=("a", "https://alpha.example.com/exhibitors"))
        t2 = threading.Thread(target=call_api, args=("b", "https://beta.example.com/exhibitors"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    st_a = get_scrape_progress(job_id=results["a"]["job_id"])
    st_b = get_scrape_progress(job_id=results["b"]["job_id"])
    assert st_a["records_found"] == 3
    assert st_a["phase"] == "COMPLETE"
    assert st_b["records_found"] == 5
    assert st_b["phase"] == "COMPLETE"


# ==============================================================================
# Final Progress Tracking Gap Fixes (Legacy _legacy_scrape & Frontend job_id)
# ==============================================================================


def test_legacy_browser_strategy_uses_job_id_and_never_touches_default():
    from app.agents.universal_scraper import _execute_browser_strategy
    from app.models.site_profile import SiteProfile

    progress_tracker.start("https://default.example.com")  # sets "default"
    before_default = progress_tracker.get_status("default")

    profile = SiteProfile(url="https://legacy.example.com", is_html=True, javascript_required=True)
    res = ScrapeResult(source_url="https://legacy.example.com", started_at=datetime.now(timezone.utc))

    class FakeBrowser:
        def render(self, url, budget=None):
            return type(
                "RenderRes",
                (),
                {
                    "rendered_html": "<html><body><div class='exhibitor-card'><h2>Legacy Co</h2><span>Booth L-1</span></div></body></html>",
                    "final_url": url,
                    "requests_made": 1,
                    "intercepted_apis": [],
                    "errors": [],
                },
            )()

    _execute_browser_strategy(
        "https://legacy.example.com",
        profile,
        res,
        ScrapeBudget(max_pages=2, max_records=10),
        browser_client=FakeBrowser(),
        job_id="legacy-job-123",
    )
    after_default = progress_tracker.get_status("default")
    assert after_default["message"] == before_default["message"]


def test_api_scrape_respects_supplied_job_id_generates_fallback_and_rejects_duplicates():
    import pytest
    from fastapi import HTTPException
    from app.ui.server import HTML_DASHBOARD, JOB_STORE

    # Frontend submits clientJobId before starting scrape & polls with ?job_id=...
    assert "job_id: clientJobId" in HTML_DASHBOARD
    assert "startProgressPolling(clientJobId)" in HTML_DASHBOARD
    assert "/api/scrape/progress?job_id=${encodeURIComponent(jobId)}" in HTML_DASHBOARD
    assert "st.phase === 'COMPLETE' || st.phase === 'ERROR'" in HTML_DASHBOARD

    def ok_scrape(url, budget=None, job_id=None):
        return ScrapeResult(
            job_id=job_id,
            source_url=url,
            final_url=url,
            success=True,
            records=[ExhibitorRecord(company_name="Supplied Co", booth="S-1", source_url=url)],
            started_at=datetime.now(timezone.utc),
        )

    saved_store = dict(JOB_STORE)
    try:
        with patch("app.ui.server.scrape", side_effect=ok_scrape):
            # 1. Supplied valid job_id
            out_supplied = api_scrape(ScrapeRequest(url="https://supplied.example.com", job_id="client_job_001"))
            assert out_supplied["job_id"] == "client_job_001"
            assert get_scrape_progress(job_id="client_job_001")["phase"] == "COMPLETE"

            # 2. Duplicate job_id rejected with 409
            with pytest.raises(HTTPException) as dup_exc:
                api_scrape(ScrapeRequest(url="https://supplied.example.com", job_id="client_job_001"))
            assert dup_exc.value.status_code == 409

            # 3. Invalid job_id format rejected with 400
            with pytest.raises(HTTPException) as bad_exc:
                api_scrape(ScrapeRequest(url="https://supplied.example.com", job_id="bad id!"))
            assert bad_exc.value.status_code == 400

            # 4. Omitted job_id auto-generates unique id
            out_auto = api_scrape(ScrapeRequest(url="https://auto.example.com"))
            assert out_auto["job_id"] and out_auto["job_id"] != "client_job_001"
    finally:
        JOB_STORE.clear()
        JOB_STORE.update(saved_store)


def test_concurrent_frontend_jobs_poll_own_progress_including_failure(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from app.ui.server import JOB_STORE

    saved_store = dict(JOB_STORE)
    mid_snapshots = {}

    def staged_scrape(url, budget=None, job_id=None):
        if job_id == "fe_job_ok":
            progress_tracker.update(phase="EXTRACTION", message="OK running", percent=55, records_found=7, job_id=job_id)
            time.sleep(0.05)
            mid_snapshots["ok_during"] = get_scrape_progress(job_id="fe_job_ok")
            return ScrapeResult(
                job_id=job_id,
                source_url=url,
                final_url=url,
                success=True,
                records=[ExhibitorRecord(company_name="FE Co", booth="F-1", source_url=url)],
                started_at=datetime.now(timezone.utc),
            )
        progress_tracker.update(phase="API", message="Fail running", percent=30, records_found=2, job_id=job_id)
        mid_snapshots["fail_during"] = get_scrape_progress(job_id="fe_job_fail")
        raise RuntimeError("Simulated frontend job crash")

    try:
        monkeypatch.setattr("app.ui.server.scrape", staged_scrape)
        res_holder = {}

        def run_ok():
            res_holder["ok"] = api_scrape(ScrapeRequest(url="https://ok.example.com", job_id="fe_job_ok"))

        def run_fail():
            with pytest.raises(HTTPException) as exc:
                api_scrape(ScrapeRequest(url="https://fail.example.com", job_id="fe_job_fail"))
            res_holder["fail_status"] = exc.value.status_code

        t1 = threading.Thread(target=run_ok)
        t2 = threading.Thread(target=run_fail)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert mid_snapshots["ok_during"]["percent"] == 55
        assert mid_snapshots["fail_during"]["percent"] == 30
        assert res_holder["fail_status"] == 500
        assert get_scrape_progress(job_id="fe_job_ok")["phase"] == "COMPLETE"
        assert get_scrape_progress(job_id="fe_job_fail")["phase"] == "ERROR"
        assert get_scrape_progress(job_id="fe_job_fail")["active"] is False
    finally:
        JOB_STORE.clear()
        JOB_STORE.update(saved_store)
