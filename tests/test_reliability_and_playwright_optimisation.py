"""
Regression tests for Agent 1 Functional Reliability Fixes & Playwright Optimisation (Stages 1-6).
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
import pytest
from fastapi import HTTPException

from app.agents.workflow_coordinator import WorkflowCoordinator, legacy_to_adaptive
from app.browser.interactive import InteractiveDOMExplorer
from app.core.budget import DualTrackBudget
from app.core.contracts import EvidenceTier
from app.core.diagnostics import FailureCategory
from app.discovery.http import HTTPTimeoutError
from app.discovery.pagination import detect_pagination
from app.extraction.deduplicator import deduplicate_with_stats
from app.extraction.detail_enricher import enrich_records
from app.extraction.pagination_executor import fetch_pages
from app.guardrails.url import DNSResolutionError, InvalidURLError
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.ui.server import HTML_DASHBOARD, JOB_STORE, MAX_JOB_STORE_SIZE, ScrapeRequest, _store_job_entry, api_scrape


# ==============================================================================
# Stage 1 — URL Validation & Human-Readable Error Mapping
# ==============================================================================


@pytest.mark.parametrize("bad_url", ["", "   ", "ftp://example.com", "https://", "http://127.0.0.1/admin", "not a url"])
def test_stage1_api_scrape_rejects_malformed_and_unsafe_urls_with_400(bad_url):
    with pytest.raises(HTTPException) as exc_info:
        api_scrape(ScrapeRequest(url=bad_url))
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "The URL entered is invalid. Please provide a valid exhibitor directory URL."


def test_stage1_workflow_maps_url_dns_timeout_and_internal_errors_cleanly():
    cases = [
        (InvalidURLError("bad syntax"), FailureCategory.URL_VALIDATION_FAILURE.value, "The URL entered is invalid."),
        (DNSResolutionError("getaddrinfo failed"), FailureCategory.DNS_OR_CONNECTION_FAILURE.value, "We could not locate this website."),
        (HTTPTimeoutError("Read timed out"), FailureCategory.HTTP_FAILURE.value, "The website took too long to respond."),
        (RuntimeError("secret internal traceback XYZ"), FailureCategory.CANDIDATE_EXTRACTION_FAILURE.value, "Something went wrong while processing this directory."),
    ]
    for exc, expected_cat, expected_prefix in cases:
        coord = WorkflowCoordinator("https://example.com/exhibitors")
        with (
            patch("app.agents.workflow_coordinator.discover_site", side_effect=exc),
            patch("app.agents.universal_scraper.discover_site", side_effect=exc),
        ):
            res = coord.run()
        assert res.success is False
        diag = res.observability["stage_diagnostics"]
        assert diag["primary_failure_category"] == expected_cat
        assert res.fallback_reason.startswith(expected_prefix)
        assert "secret internal traceback XYZ" not in res.fallback_reason


# ==============================================================================
# Stage 2 — Emergency Salvage Through Phase 4
# ==============================================================================


def test_stage2_emergency_salvage_routes_through_phase4_and_filters_review_reject():
    coord = WorkflowCoordinator("https://example.com/exhibitors", budget=ScrapeBudget(max_records=10))
    coord.static_strategy = "HTML"
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Confirmed Corp", booth="A-10", source_url="https://example.com"),
            "https://example.com",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Weak Name Only", source_url="https://example.com"),
            "https://example.com",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Privacy Policy", source_url="https://example.com"),
            "https://example.com",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
    ]
    with (
        patch.object(coord, "_run_phase_1", return_value=(None, [], False, False, None)),
        patch.object(coord, "_run_phase_2", side_effect=RuntimeError("Phase 2 boom")),
    ):
        res = coord.run()

    assert res.success is True
    assert [r.company_name for r in res.records] == ["Confirmed Corp"]
    assert len(res.observability["review_records"]) == 1
    assert res.observability["review_records"][0]["company_name"] == "Weak Name Only"
    assert len(res.rejected_records) == 1
    assert res.rejected_records[0]["company_name"] == "Privacy Policy"


def test_stage2_emergency_salvage_does_not_leak_unclassified_when_phase4_fails():
    coord = WorkflowCoordinator("https://example.com/exhibitors", budget=ScrapeBudget(max_records=10))
    coord.static_strategy = "HTML"
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Raw Unclassified", source_url="https://example.com"),
            "https://example.com",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        )
    ]
    with (
        patch.object(coord, "_run_phase_1", return_value=(None, [], False, False, None)),
        patch.object(coord, "_run_phase_2", side_effect=RuntimeError("Phase 2 boom")),
        patch.object(coord, "_run_phase_4", side_effect=RuntimeError("Phase 4 boom")),
    ):
        res = coord.run()

    assert res.success is False
    assert res.records == []
    assert len(res.observability["salvage_candidates_unclassified"]) == 1


# ==============================================================================
# Stage 3 — REVIEW-Only Outcome Classification
# ==============================================================================


def test_stage3_review_only_outcome_reports_classification_uncertainty():
    coord = WorkflowCoordinator("https://example.com/exhibitors", budget=ScrapeBudget(max_records=10))
    coord.static_strategy = "HTML"
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Uncertain Vendor", source_url="https://example.com"),
            "https://example.com",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        )
    ]
    from app.agents.workflow_coordinator import ArbitrationDecision
    with (
        patch.object(coord, "_run_phase_1", return_value=(None, [], False, False, None)),
        patch.object(coord, "_run_phase_2", return_value=False),
        patch.object(coord.arbiter, "evaluate", return_value=(ArbitrationDecision.RECONCILIATION_READY, "ok")),
    ):
        res = coord.run()

    assert res.success is False
    assert len(res.records) == 0
    assert len(res.observability["review_records"]) == 1
    diag = res.observability["stage_diagnostics"]
    assert diag["primary_failure_category"] == FailureCategory.CLASSIFICATION_UNCERTAINTY.value
    assert "require manual review" in res.fallback_reason.lower()


# ==============================================================================
# Stage 4 — Deduplication ID Conflict Guard & rel="next" / Alphabetical Pagination
# ==============================================================================


def test_stage4_conflicting_exhibitor_ids_not_merged_on_shared_detail_url_or_website():
    r1 = ExhibitorRecord(
        exhibitor_id="ID-1",
        company_name="Shared Brand",
        detail_url="https://example.com/exh/shared",
        website="https://shared.com",
        source_url="https://example.com",
    )
    r2 = ExhibitorRecord(
        exhibitor_id="ID-2",
        company_name="Shared Brand",
        detail_url="https://example.com/exh/shared",
        website="https://shared.com",
        booth="B-9",
        source_url="https://example.com",
    )
    unique, dups = deduplicate_with_stats([r1, r2])
    assert len(unique) == 2
    assert dups == 0


def test_stage4_rel_next_pagination_detection_and_execution(monkeypatch):
    p1_html = '<html><body><a rel="next" href="/exhibitors?cursor=abc">Next</a></body></html>'
    p2_html = '<html><body><div class="exhibitor-card"><h2>Alpha Corp</h2><span>Booth A-1</span></div></body></html>'

    info = detect_pagination("https://example.com/exhibitors", [], html=p1_html)
    assert info["has_pagination"] is True
    assert info["signals"][0]["type"] == "rel_next"

    class MockResp:
        def __init__(self, text):
            self.text = text
            self.ok = True
            self.status_code = 200

    monkeypatch.setattr("app.extraction.pagination_executor.requests.get", lambda url, **kw: MockResp(p2_html))
    pages = list(
        fetch_pages(
            "https://example.com/exhibitors",
            info["signals"][0]["parameter"],
            start_page=2,
            budget=ScrapeBudget(max_pages=5),
            next_url=info["signals"][0]["next_url"],
        )
    )
    assert len(pages) == 1
    assert "Alpha Corp" in pages[0]["content"]


def test_stage4_alphabetical_pagination_detection_and_execution(monkeypatch):
    links = [
        "https://example.com/exhibitors?letter=A",
        "https://example.com/exhibitors?letter=B",
        "https://example.com/exhibitors?letter=C",
    ]
    info = detect_pagination("https://example.com/exhibitors", links)
    assert info["has_pagination"] is True
    assert info["signals"][0]["type"] == "alphabetical"
    assert info["signals"][0]["letters"] == ["A", "B", "C"]

    class MockResp:
        def __init__(self, url):
            self.text = f"<html><body>{url}</body></html>"
            self.ok = True
            self.status_code = 200

    monkeypatch.setattr("app.extraction.pagination_executor.requests.get", lambda url, **kw: MockResp(url))
    pages = list(
        fetch_pages(
            "https://example.com/exhibitors",
            info["signals"][0]["parameter"],
            budget=ScrapeBudget(max_pages=2),
            letters=info["signals"][0]["letters"],
        )
    )
    assert len(pages) == 2
    assert "letter=A" in pages[0]["url"]
    assert "letter=B" in pages[1]["url"]


# ==============================================================================
# Stage 5 — Playwright Detail Cleanup & Skipping Redundant DOM Parse
# ==============================================================================


def test_stage5_interactive_explorer_can_skip_redundant_association_parse():
    explorer = InteractiveDOMExplorer(budget=DualTrackBudget(), base_url="https://example.com")
    mock_page = MagicMock()
    mock_page.content.return_value = "<html><body><div>Sample</div></body></html>"
    with (
        patch.object(explorer.hydration_monitor, "wait_for_hydration"),
        patch.object(explorer.scroll_controller, "execute_virtual_scroll", return_value=(0, False)),
        patch.object(explorer.load_more_controller, "execute_load_more", return_value=(0, False)),
        patch.object(explorer.matcher, "extract_associations") as mock_match,
    ):
        res = explorer.explore_directory(mock_page, enable_modals=False, extract_associations=False)
    assert not mock_match.called
    assert res.final_dom_html == "<html><body><div>Sample</div></body></html>"


def test_stage5_detail_enricher_closes_spa_page_context_browser_and_playwright():
    rec = ExhibitorRecord(company_name="SPA Co", detail_url="https://example.com/exh/spa", source_url="https://example.com")
    mock_http_resp = MagicMock(content='<div id="root"></div><script src="/_next/app.js"></script>', final_url="https://example.com/exh/spa")

    mock_page = MagicMock()
    mock_page.content.return_value = "<html><body><h1>SPA Co</h1><p>Booth S-42</p></body></html>"
    mock_page.url = "https://example.com/exh/spa"
    mock_context = MagicMock()
    mock_context.new_page.return_value = mock_page
    mock_browser = MagicMock()
    mock_browser.new_context.return_value = mock_context
    mock_pw = MagicMock()
    mock_pw.chromium.launch.return_value = mock_browser

    with (
        patch("app.extraction.detail_enricher.fetch_url", return_value=mock_http_resp),
        patch("playwright.sync_api.sync_playwright", return_value=MagicMock(start=MagicMock(return_value=mock_pw))),
    ):
        enrich_records([rec], budget=ScrapeBudget(max_requests=5), current_requests=0)

    assert mock_page.close.called
    assert mock_context.close.called
    assert mock_browser.close.called
    assert mock_pw.stop.called


# ==============================================================================
# Stage 6 — Bounded JOB_STORE & Frontend REVIEW-Only Copy
# ==============================================================================


def test_stage6_job_store_bounded_retention_and_frontend_review_copy():
    saved_store = dict(JOB_STORE)
    try:
        JOB_STORE.clear()
        for i in range(MAX_JOB_STORE_SIZE + 5):
            _store_job_entry(f"job-{i}", {"job_id": f"job-{i}"})
        assert len(JOB_STORE) == MAX_JOB_STORE_SIZE
        assert "job-0" not in JOB_STORE
        assert f"job-{MAX_JOB_STORE_SIZE + 4}" in JOB_STORE
    finally:
        JOB_STORE.clear()
        JOB_STORE.update(saved_store)

    assert "Potential Exhibitors Require Manual Review" in HTML_DASHBOARD
