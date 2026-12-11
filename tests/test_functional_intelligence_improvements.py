"""
Targeted verification suite for Functional Intelligence & Extraction Reliability improvements (Stages A-F).
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.agents.workflow_coordinator import ArbitrationDecision, WorkflowCoordinator, legacy_to_adaptive
from app.browser.interactive import (
    InteractiveConfig,
    InteractiveDOMExplorer,
    LoadMoreController,
    ModalDetailController,
    VirtualScrollController,
)
from app.core.budget import DualTrackBudget
from app.core.contracts import CandidateProvenance, EvidenceTier
from app.core.diagnostics import FailureCategory
from app.core.progress import progress_tracker
from app.discovery.api_surface import EndpointCandidate
from app.discovery.api_verifier import CollectionVerificationResult, CollectionVerifier
from app.discovery.http import FetchResponse
from app.extraction.api_pagination import determine_api_pagination
from app.extraction.api_pagination_adaptive import AdaptiveAPIPaginator, PaginationStatus, PaginationStyle
from app.models.exhibitor import ExhibitorRecord
from app.models.extraction_quality import QualityStatus
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.quality.classifier import EventRole, ExhibitorClassification, classify_exhibitor_candidate
from app.quality.evaluator import evaluate_extraction_quality
from app.ui.server import JOB_STORE, ScrapeRequest, api_scrape, serve_dashboard


# ==============================================================================
# Stage A — Classification Reliability (Boothless / Hall-less Directories)
# ==============================================================================


def test_boothless_directory_company_with_website_promoted_to_keep():
    res_corp = classify_exhibitor_candidate(
        name="Beta Robotics Inc.",
        source_url="https://expo.example.com/exhibitors",
        website="https://betarobotics.com",
        container_classes=["exhibitor-card"],
    )
    assert res_corp.action == "KEEP"
    assert res_corp.classification == ExhibitorClassification.LIKELY_EXHIBITOR
    assert res_corp.is_genuine_exhibitor is True

    res_multi = classify_exhibitor_candidate(
        name="Siemens Mobility",
        source_url="https://expo.example.com/directory",
        website="https://mobility.siemens.com",
        container_classes=["directory-item"],
    )
    assert res_multi.action == "KEEP"
    assert res_multi.classification == ExhibitorClassification.LIKELY_EXHIBITOR

    # Isolated uncorroborated name without website/detail/booth remains REVIEW
    res_uncertain = classify_exhibitor_candidate(
        name="Beta Uncertain",
        source_url="https://expo.example.com/directory",
        container_classes=["directory-item"],
    )
    assert res_uncertain.action == "REVIEW"


def test_sponsor_and_speaker_still_rejected_without_booth():
    res_sponsor = classify_exhibitor_candidate(
        name="Acme Media Group Ltd.",
        source_url="https://expo.example.com/exhibitors",
        website="https://acmemedia.com",
        container_classes=["sponsor-card", "exhibitor-list"],
        surrounding_text="Platinum Sponsor",
    )
    assert res_sponsor.action == "REJECT"
    assert res_sponsor.event_role == EventRole.SPONSOR

    res_exhibiting_sponsor = classify_exhibitor_candidate(
        name="ABB Power Systems Ltd.",
        source_url="https://expo.example.com/exhibitors",
        booth="A-101",
        container_classes=["sponsor-card", "exhibitor-list"],
        surrounding_text="Gold Sponsor",
    )
    assert res_exhibiting_sponsor.action == "KEEP"

    res_speaker = classify_exhibitor_candidate(
        name="Dr. Jane Doe",
        source_url="https://expo.example.com/exhibitors",
        website="https://janedoe.org",
        container_classes=["speaker-card", "exhibitor-list"],
    )
    assert res_speaker.action == "REJECT"
    assert res_speaker.event_role == EventRole.SPEAKER


# ==============================================================================
# Stage B — Interactive Browser Stopping Conditions & Limit Reporting
# ==============================================================================


def test_virtual_scroll_and_load_more_limit_detection():
    cfg = InteractiveConfig(max_scroll_attempts=2, max_interaction_attempts=2, max_modal_samples=2)
    explorer = InteractiveDOMExplorer(budget=DualTrackBudget(max_pages=5), config=cfg, base_url="https://example.com")

    page = MagicMock()
    page.content.return_value = "<html><body></body></html>"

    # Scroll always grows -> hits max_scroll_attempts=2 without plateau
    explorer.hydration_monitor.wait_for_hydration = MagicMock()
    explorer.scroll_controller.find_scrollable_container = MagicMock(return_value=None)
    explorer.scroll_controller._scroll_step = MagicMock(side_effect=[(400.0, 2000.0), (800.0, 2000.0)])
    explorer.scroll_controller._count_cards = MagicMock(side_effect=[5, 10, 15])

    # Load More always finds a visible enabled button and grows -> hits max_interaction_attempts=2
    mock_btn = MagicMock()
    explorer.load_more_controller.find_load_more_button = MagicMock(return_value=mock_btn)
    explorer.load_more_controller._count_cards = MagicMock(side_effect=[15, 20, 25])

    res = explorer.explore_directory(page, enable_scroll=True, enable_load_more=True, enable_modals=False, extract_associations=False)
    assert res.scroll_iterations == 2
    assert res.load_more_clicks == 2
    assert res.scroll_limit_reached is True
    assert res.load_more_limit_reached is True
    assert "SCROLL:MAX_SCROLL_ATTEMPTS_REACHED" in res.stopping_reason
    assert "LOAD_MORE:MAX_INTERACTION_ATTEMPTS_REACHED" in res.stopping_reason


def test_load_more_vanishing_button_reports_natural_completion():
    cfg = InteractiveConfig(max_interaction_attempts=5)
    lm = LoadMoreController(config=cfg)
    page = MagicMock()
    btn = MagicMock()
    # First call finds button, second call returns None (exhausted cleanly)
    lm.find_load_more_button = MagicMock(side_effect=[btn, None])
    lm._count_cards = MagicMock(side_effect=[10, 20])
    clicks, plateau = lm.execute_load_more(page)
    assert clicks == 1
    assert plateau is False
    assert lm.last_stop_reason == "NO_MORE_BUTTON"


def test_modal_limit_reached_propagates_to_explorer_and_coordinator():
    cfg = InteractiveConfig(max_modal_samples=2)
    modal_ctrl = ModalDetailController(config=cfg, base_url="https://example.com")
    page = MagicMock()

    triggers = [MagicMock(), MagicMock(), MagicMock(), MagicMock()]
    modal_ctrl._find_modal_triggers = MagicMock(return_value=triggers)
    modal_ctrl._last_raw_trigger_count = 4
    modal_ctrl._open_and_extract_modal = MagicMock(
        side_effect=[
            {"company_name": "Alpha Inc", "text": "Booth A1", "associations": []},
            {"company_name": "Beta LLC", "text": "Booth B2", "associations": []},
        ]
    )
    out = modal_ctrl.explore_modals(page, max_samples=2)
    assert len(out) == 2
    assert modal_ctrl.last_triggers_found == 4
    assert modal_ctrl.last_modal_limit_reached is True


# ==============================================================================
# Stage C — Cursor, Next-Link & Offset API Pagination Wiring in Phase 2
# ==============================================================================


def test_api_verifier_infers_cursor_and_next_link_styles():
    v = CollectionVerifier(base_url="https://expo.example.com")

    res_cursor = v._evaluate_payload_schema(
        {
            "exhibitors": [{"company_name": "Alpha Corp", "booth": "A1"}],
            "meta": {"next_cursor": "cur_abc", "total": 20},
        },
        "https://expo.example.com/api/list",
    )
    assert res_cursor.is_verified is True
    assert res_cursor.pagination_style == "CURSOR"
    assert len(res_cursor.initial_records) == 1
    assert isinstance(res_cursor.initial_payload, dict)

    res_next = v._evaluate_payload_schema(
        {
            "exhibitors": [{"company_name": "Beta Inc", "booth": "B2"}],
            "_links": {"next": {"href": "/api/list?page=2"}},
        },
        "https://expo.example.com/api/list?page=1",
    )
    assert res_next.is_verified is True
    assert res_next.pagination_style == "NEXT_LINK"


def test_determine_api_pagination_reports_cursor_and_next_link():
    cur_info = determine_api_pagination(
        "https://expo.example.com/api/exhibitors",
        initial_payload={"meta": {"next_cursor": "c2"}, "data": []},
    )
    assert cur_info["pagination_style"] == "CURSOR"
    assert cur_info["cursor_token"] == "c2"

    nxt_info = determine_api_pagination(
        "https://expo.example.com/api/exhibitors",
        initial_payload={"links": {"next": "/api/exhibitors?page=2"}, "data": []},
    )
    assert nxt_info["pagination_style"] == "NEXT_LINK"
    assert nxt_info["next_link_url"] == "/api/exhibitors?page=2"


def test_phase2_case_c_executes_cursor_and_sets_budget_limit(monkeypatch):
    coord = WorkflowCoordinator(
        "https://expo.example.com/directory",
        budget=ScrapeBudget(max_pages=2, max_records=100, max_requests=10),
    )
    profile = SimpleNamespace(
        url="https://expo.example.com/directory",
        initial_content="<script>fetch('/api/exhibitors')</script>",
        is_json=False,
        api_candidates=[],
    )
    candidate = EndpointCandidate(url="https://expo.example.com/api/exhibitors", source="script", score=90)
    verification = CollectionVerificationResult(
        is_verified=True,
        endpoint_url=candidate.url,
        collection_key="exhibitors",
        records_sample=[{"company_name": "Alpha Inc", "booth": "A1"}],
        initial_records=[{"company_name": "Alpha Inc", "booth": "A1"}],
        initial_payload={
            "exhibitors": [{"company_name": "Alpha Inc", "booth": "A1"}],
            "meta": {"next_cursor": "tok_2", "total": 10},
        },
        total_count=10,
        pagination_style="CURSOR",
    )

    seen_urls = []

    def fake_fetch(url, *args, **kwargs):
        seen_urls.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={},
            content='{"exhibitors":[{"company_name":"Beta Corp","booth":"B2"}],"meta":{"next_cursor":"tok_3","total":10}}',
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)

    with (
        patch("app.agents.workflow_coordinator.APISurfaceScanner.scan", return_value=[candidate]),
        patch("app.agents.workflow_coordinator.CollectionVerifier.verify_endpoint", return_value=verification),
    ):
        result = ScrapeResult(
            source_url="https://expo.example.com/directory",
            started_at=datetime.now(timezone.utc),
        )
        ok = coord._run_phase_2(profile, result)

    assert ok is True
    assert coord.observability["api_pagination_style"] == "CURSOR"
    assert coord.observability["api_pagination_status"] == PaginationStatus.HALTED_PAGE_LIMIT.value
    assert coord.budget_limited is True
    assert any("cursor=tok_2" in u for u in seen_urls)
    assert len(coord.api_records) == 2


def test_phase2_case_c_executes_next_link_pagination(monkeypatch):
    coord = WorkflowCoordinator(
        "https://expo.example.com/directory",
        budget=ScrapeBudget(max_pages=5, max_records=100, max_requests=10),
    )
    profile = SimpleNamespace(
        url="https://expo.example.com/directory",
        initial_content="<script>fetch('/api/feed?page=1')</script>",
        is_json=False,
        api_candidates=[],
    )
    candidate = EndpointCandidate(url="https://expo.example.com/api/feed?page=1", source="script", score=90)
    verification = CollectionVerificationResult(
        is_verified=True,
        endpoint_url=candidate.url,
        collection_key="exhibitors",
        records_sample=[{"company_name": "Alpha Inc", "booth": "A1"}],
        initial_records=[{"company_name": "Alpha Inc", "booth": "A1"}],
        initial_payload={
            "exhibitors": [{"company_name": "Alpha Inc", "booth": "A1"}],
            "_links": {"next": {"href": "/api/feed?page=2"}},
        },
        pagination_style="NEXT_LINK",
    )

    seen_urls = []

    def fake_fetch(url, *args, **kwargs):
        seen_urls.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={},
            content='{"exhibitors":[{"company_name":"Gamma LLC","booth":"C3"}]}',
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    with (
        patch("app.agents.workflow_coordinator.APISurfaceScanner.scan", return_value=[candidate]),
        patch("app.agents.workflow_coordinator.CollectionVerifier.verify_endpoint", return_value=verification),
    ):
        result = ScrapeResult(
            source_url="https://expo.example.com/directory",
            started_at=datetime.now(timezone.utc),
        )
        ok = coord._run_phase_2(profile, result)

    assert ok is True
    assert coord.observability["api_pagination_style"] == "NEXT_LINK"
    assert coord.observability["api_pagination_status"] == PaginationStatus.COMPLETED_END_OF_COLLECTION.value
    assert coord.budget_limited is False
    assert any("/api/feed?page=2" in u for u in seen_urls)
    assert len(coord.api_records) == 2


def test_adaptive_offset_pagination_with_initial_records_does_not_skip_first_step(monkeypatch):
    offsets = []

    def fake_fetch(url, *args, **kwargs):
        offsets.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={},
            content='{"items":[]}',
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url="https://expo.example.com")
    res = paginator.paginate(
        endpoint_url="https://expo.example.com/api/items?offset=0",
        style=PaginationStyle.OFFSET,
        budget=DualTrackBudget(max_pages=5, max_records=100),
        initial_records=[{"name": f"Co {i}"} for i in range(20)],
        initial_payload={"items": [{"name": f"Co {i}"} for i in range(20)]},
    )
    assert any("offset=20" in u for u in offsets)
    assert res.status == PaginationStatus.COMPLETED_END_OF_COLLECTION


# ==============================================================================
# Stage D & Stage E — Quality Statuses, Early Exits, Accounting, Progress & UI
# ==============================================================================


def test_evaluator_returns_review_required_when_zero_keep_and_review_present():
    q_rev = evaluate_extraction_quality(records=[], review_count=4)
    assert q_rev.quality_status == QualityStatus.REVIEW_REQUIRED
    assert q_rev.review_count == 4

    q_fail = evaluate_extraction_quality(records=[], review_count=0)
    assert q_fail.quality_status == QualityStatus.FAILED


def test_early_exits_set_explicit_quality_status_and_stopping_reason():
    for pv_status, expected_stop in [
        ("NON_DIRECTORY_PAGE", "NON_DIRECTORY_PAGE"),
        ("EMPTY_DIRECTORY", "EMPTY_DIRECTORY"),
    ]:
        coord = WorkflowCoordinator("https://example.com", budget=ScrapeBudget())
        mock_profile = SimpleNamespace(
            url="https://example.com",
            initial_content="<html></html>",
            access_verification={"is_accessible": True},
            page_verification={"status": pv_status},
        )
        with patch.object(coord, "_run_phase_1", return_value=(mock_profile, [], False, False, None)):
            res = coord.run()
        assert res.success is False
        assert res.quality_status == QualityStatus.FAILED.value
        assert coord.observability["stopping_reason"] == expected_stop
        assert coord.observability["completeness_verification"] == "NONE"


def test_phase4_accounting_and_review_only_run():
    coord = WorkflowCoordinator("https://example.com/dir", budget=ScrapeBudget(max_records=50))
    keep_1 = ExhibitorRecord(company_name="Alpha Optics Corp", booth="A-10", source_url="https://example.com/dir")
    keep_2 = ExhibitorRecord(company_name="Alpha Optics Corp", booth="A-10", source_url="https://example.com/dir")
    review_1 = ExhibitorRecord(company_name="Gamma Holdings", source_url="https://example.com/dir")
    reject_1 = ExhibitorRecord(company_name="Privacy Policy", source_url="https://example.com/dir")

    coord.static_records = [
        legacy_to_adaptive(r, "https://example.com/dir", EvidenceTier.TIER_3_CONTAINER_DOM)
        for r in [keep_1, keep_2, review_1, reject_1]
    ]
    with (
        patch.object(coord, "_run_phase_1", return_value=(None, [], False, False, None)),
        patch.object(coord, "_run_phase_2", return_value=False),
        patch.object(coord.arbiter, "evaluate", return_value=(ArbitrationDecision.RECONCILIATION_READY, "ok")),
    ):
        res = coord.run()

    acct = coord.observability["phase4_accounting"]
    assert acct["total_candidates"] == acct["pre_reconcile_kept"] + acct["pre_reconcile_rejected"]
    assert acct["verified_exhibitors"] + acct["likely_exhibitors"] == acct["final_keep_count"] == len(res.records)
    assert acct["review_count"] == 1
    assert acct["rejected_count"] >= 1

    # REVIEW-only run sets REVIEW_REQUIRED + PARTIAL completeness
    coord_rev = WorkflowCoordinator("https://example.com/dir", budget=ScrapeBudget(max_records=50))
    coord_rev.static_records = [legacy_to_adaptive(review_1, "https://example.com/dir", EvidenceTier.TIER_3_CONTAINER_DOM)]
    with (
        patch.object(coord_rev, "_run_phase_1", return_value=(None, [], False, False, None)),
        patch.object(coord_rev, "_run_phase_2", return_value=False),
        patch.object(coord_rev.arbiter, "evaluate", return_value=(ArbitrationDecision.RECONCILIATION_READY, "ok")),
    ):
        res_rev = coord_rev.run()
    assert res_rev.success is False
    assert res_rev.quality_status == QualityStatus.REVIEW_REQUIRED.value
    assert coord_rev.observability["completeness_verification"] == "PARTIAL"


def test_api_scrape_progress_states_for_review_and_failure(monkeypatch):
    res_review = MagicMock(
        job_id="job-rev-ui",
        success=False,
        strategy="HTML",
        records=[],
        rejected_records=[],
        pages_scraped=1,
        requests_made=1,
        duration_seconds=0.5,
        quality_status="REVIEW_REQUIRED",
        quality_score=0.0,
        fallback_reason="Manual review required.",
        errors=[],
        observability={
            "stage_diagnostics": {
                "has_failures": True,
                "primary_failure_category": FailureCategory.CLASSIFICATION_UNCERTAINTY.value,
                "primary_user_message": "Manual review required.",
            },
            "review_records": [{"company_name": "Gamma", "confidence": 0.25, "reasons": ["Low"], "status": "PENDING_REVIEW"}],
        },
    )
    monkeypatch.setattr("app.ui.server.scrape", lambda url, budget, job_id=None: res_review)
    out = api_scrape(ScrapeRequest(url="https://example.com", job_id="job-rev-ui"))
    assert out["quality_status"] == "REVIEW_REQUIRED"
    st = progress_tracker.get_status(job_id="job-rev-ui")
    assert st["phase"] == "REVIEW_REQUIRED"
    assert st["active"] is False

    res_blocked = MagicMock(
        job_id="job-blk-ui",
        success=False,
        strategy="HTML",
        records=[],
        rejected_records=[],
        pages_scraped=1,
        requests_made=1,
        duration_seconds=0.3,
        quality_status="FAILED",
        quality_score=0.0,
        fallback_reason="CAPTCHA detected",
        errors=[],
        observability={
            "stage_diagnostics": {
                "has_failures": True,
                "primary_failure_category": FailureCategory.ACCESS_RESTRICTED.value,
                "primary_user_message": "CAPTCHA detected",
            }
        },
    )
    monkeypatch.setattr("app.ui.server.scrape", lambda url, budget, job_id=None: res_blocked)
    api_scrape(ScrapeRequest(url="https://example.com", job_id="job-blk-ui"))
    st_blk = progress_tracker.get_status(job_id="job-blk-ui")
    assert st_blk["phase"] == "BLOCKED"
    assert st_blk["active"] is False

    for jid in ("job-rev-ui", "job-blk-ui"):
        JOB_STORE.pop(jid, None)


def test_dashboard_renders_review_table_completeness_and_low_quality():
    html_text = serve_dashboard().body.decode("utf-8")
    assert 'id="reviewCandidatesSection"' in html_text
    assert 'id="reviewCandidatesBody"' in html_text
    assert 'id="scrapeCompletenessMeta"' in html_text
    assert "qualityStatus === 'REVIEW_REQUIRED'" in html_text
    assert "qualityStatus === 'LOW_QUALITY'" in html_text
    assert "compStatus === 'PARTIAL'" in html_text
    # Ensure filtering out rejected noise alone does not mark a complete run as Partial
    is_partial_start = html_text.index("const isPartial = (")
    is_partial_end = html_text.index(");", is_partial_start)
    is_partial_block = html_text[is_partial_start:is_partial_end]
    assert "rejectedList.length > 0" not in is_partial_block
    assert "reviewCount > 0" not in is_partial_block
    # Non-blocking UI job submission & sleep recovery
    assert "/api/scrape/start" in html_text
    assert "visibilitychange" in html_text
    assert "fetchCompletedJob" in html_text


def test_honorific_prefixed_business_name_not_rejected_as_speaker():
    res_co = classify_exhibitor_candidate(
        name="Shri balaji silver metal",
        source_url="https://zakdoorsandwindows.com/exhibitors",
        detail_url="https://zakdoorsandwindows.com/exhibitor/shri-balaji-silver-metal",
        container_classes=["exhibitor-card"],
    )
    assert res_co.action == "KEEP"
    assert res_co.event_role == EventRole.EXHIBITOR

    # Genuine speaker in speaker container remains rejected
    res_sp = classify_exhibitor_candidate(
        name="Shri Rajesh Kumar",
        source_url="https://expo.example.com/speakers",
        container_classes=["speaker-card"],
    )
    assert res_sp.action == "REJECT"
    assert res_sp.event_role == EventRole.SPEAKER


def test_enrich_records_concurrent_and_cooperative_cancellation(monkeypatch):
    from app.extraction.detail_enricher import enrich_records

    calls = []

    def fake_fetch(url, *args, **kwargs):
        calls.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={},
            content='<html><body><a href="https://alpha-co.com">Website</a><p>Booth A1</p></body></html>',
        )

    monkeypatch.setattr("app.extraction.detail_enricher.fetch_url", fake_fetch)

    recs = [
        ExhibitorRecord(
            company_name="Alpha Co",
            detail_url="https://expo.example.com/e/1",
            source_url="https://expo.example.com",
        ),
        ExhibitorRecord(
            company_name="Beta Co",
            detail_url="https://expo.example.com/e/2",
            source_url="https://expo.example.com",
        ),
    ]
    enriched, reqs = enrich_records(recs, budget=ScrapeBudget(max_detail_requests=10), current_requests=0, job_id="job-conc-1")
    assert reqs == 2
    assert len(calls) == 2
    assert all(r.website is not None for r in enriched)

    # Cooperative cancellation skips remaining HTTP requests immediately
    progress_tracker.cancel_job("job-cancel-1")
    calls.clear()
    recs_cancel = [
        ExhibitorRecord(
            company_name="Gamma Co",
            detail_url="https://expo.example.com/e/3",
            source_url="https://expo.example.com",
        )
    ]
    _, reqs_cancel = enrich_records(recs_cancel, budget=ScrapeBudget(max_detail_requests=10), current_requests=0, job_id="job-cancel-1")
    assert reqs_cancel == 0
    assert calls == []
    progress_tracker.reset_shutdown()


def test_async_scrape_start_get_job_and_cancel_endpoints(monkeypatch):
    import time
    from app.ui.server import api_get_job, api_scrape_cancel, api_scrape_start

    res_ok = MagicMock(
        job_id="job-async-1",
        success=True,
        strategy="HTML",
        records=[ExhibitorRecord(company_name="Acme Doors Ltd", booth="A1", source_url="https://example.com")],
        rejected_records=[],
        pages_scraped=1,
        requests_made=1,
        duration_seconds=0.2,
        quality_status="COMPLETE",
        quality_score=0.95,
        errors=[],
        observability={"stage_diagnostics": {"has_failures": False, "events": []}},
    )
    monkeypatch.setattr("app.ui.server.scrape", lambda url, budget, job_id=None: res_ok)

    start_resp = api_scrape_start(ScrapeRequest(url="https://example.com", job_id="job-async-1"))
    assert start_resp == {"job_id": "job-async-1", "status": "STARTED"}

    deadline = time.monotonic() + 3.0
    job_out = None
    while time.monotonic() < deadline:
        try:
            job_out = api_get_job("job-async-1")
            break
        except Exception:
            time.sleep(0.05)

    assert job_out is not None
    assert job_out["success"] is True
    assert job_out["records_count"] == 1

    cancel_resp = api_scrape_cancel(job_id="job-async-1")
    assert cancel_resp["status"] == "CANCEL_REQUESTED"
    JOB_STORE.pop("job-async-1", None)


def test_india_itme_exhibitors_not_rejected_by_expo_wrapper_and_categories_rejected():
    # Exhibitors inside an expo-directory / event-list wrapper must NOT be rejected as co-located event banners
    for company in [
        "ABB India Limited",
        "BATLIBOI LIMITED",
        "BIANCO S.P.A.",
        "Amritlakshmi Machine Works",
    ]:
        res = classify_exhibitor_candidate(
            name=company,
            source_url="https://visitorguide.india-itme.com/exhibitors",
            detail_url="https://visitorguide.india-itme.com/exhibitor/profile",
            container_classes=["exhibitor-card"],
            ancestor_classes=["event-directory", "expo-pavilion-wrapper"],
        )
        assert res.action == "KEEP", f"{company} unexpectedly {res.action}: {res.reasons}"

    # Zone labels, UI status words, and long machinery category filters MUST be rejected as PAGE_METADATA
    for noise in [
        "Zone 1",
        "Zone 2",
        "Found",
        "Machinery Related To Technical Textiles And Accessories",
        "Machinery Related To Engineering Products",
        "Laboratory Testing And Measuring Equipment",
        "Software For Design, Data Monitoring And Processing (Cad / Cam / Cim) And Integrated Production",
        "Technical Textile Products",
    ]:
        res_noise = classify_exhibitor_candidate(
            name=noise,
            source_url="https://visitorguide.india-itme.com/exhibitors",
            container_classes=["category-filter"],
        )
        assert res_noise.action == "REJECT", f"{noise} was not rejected: {res_noise}"


def test_hall_allocated_exhibitors_in_directory_promoted_to_keep():
    for company, hall in [
        ("ABE TEX", "5"),
        ("AGARWAL POLYPLAST", "12"),
        ("Amritlakshmi Machine Works", "14"),
        ("Bematic", "10"),
        ("YOGESH DYESTUFF PRODUCTS PRIVATE LIMTED", "7"),
    ]:
        res = classify_exhibitor_candidate(
            name=company,
            source_url="https://visitorguide.india-itme.com/exhibitors",
            hall=hall,
            container_classes=["exhibitor-card"],
        )
        assert res.action == "KEEP", f"{company} unexpectedly {res.action}: {res.reasons}"
        assert res.classification == ExhibitorClassification.LIKELY_EXHIBITOR


def test_detect_expected_total_handles_to_range_with_html_tags():
    coord = WorkflowCoordinator("https://365.medicall.in/search-products", budget=ScrapeBudget())
    html_fragment = "<p>Showing <strong>1</strong> to <strong>15</strong> of <strong>291</strong> results</p>"
    assert coord._detect_expected_total(html_fragment) == 291
    assert coord._detect_expected_total("Showing 16 - 30 of 120 exhibitors") == 120


def test_click_pagination_controller_advances_pages_and_stops_on_duplicate():
    from app.browser.interactive import ClickPaginationController

    ctrl = ClickPaginationController(config=InteractiveConfig())
    page = MagicMock()
    page.content.side_effect = [
        "<html><body>Page 1 Co</body></html>",
        "<html><body>Page 2 Co</body></html>",
        "<html><body>Page 3 Co</body></html>",
    ]
    btn = MagicMock()
    ctrl.find_next_page_control = MagicMock(side_effect=[btn, btn, None])
    ctrl._get_page_signature = MagicMock(side_effect=["sig-p1", "sig-p2", "sig-p3"])

    snaps, pages_visited, limited = ctrl.execute_click_pagination(page, max_pages=10)
    assert pages_visited == 3
    assert len(snaps) == 3
    assert limited is False
    assert ctrl.last_stop_reason == "NO_NEXT_PAGE"

    # Respects max_pages limit when more pages still exist
    ctrl2 = ClickPaginationController(config=InteractiveConfig())
    page2 = MagicMock()
    page2.content.side_effect = [
        "<html><body>P1</body></html>",
        "<html><body>P2</body></html>",
    ]
    ctrl2.find_next_page_control = MagicMock(return_value=btn)
    ctrl2._get_page_signature = MagicMock(side_effect=["s1", "s2"])
    snaps2, visited2, limited2 = ctrl2.execute_click_pagination(page2, max_pages=2)
    assert visited2 == 2
    assert len(snaps2) == 2
    assert limited2 is True
    assert ctrl2.last_stop_reason == "MAX_PAGES_REACHED"
