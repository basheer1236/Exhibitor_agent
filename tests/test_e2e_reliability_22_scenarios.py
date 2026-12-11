"""
Stage G — End-to-End Integration & Reliability Verification Matrix.
Covers URL/error user-facing messages, empty/non-directory/restricted/CAPTCHA,
partial HTML pagination, and deduplication edge cases.
"""

from unittest.mock import patch

from app.agents.workflow_coordinator import WorkflowCoordinator
from app.core.diagnostics import FailureCategory
from app.discovery.page_verifier import AccessStatus, PageVerificationStatus
from app.extraction.deduplicator import deduplicate_with_stats
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.site_profile import SiteProfile


def test_e2e_empty_directory_and_non_directory_messages():
    # Empty directory
    empty_profile = SiteProfile(
        url="https://example.com/exhibitors",
        is_html=True,
        initial_content="<html><body><h1>Exhibitors</h1></body></html>",
        access_verification={"status": AccessStatus.ACCESSIBLE.value, "is_accessible": True},
        page_verification={"status": PageVerificationStatus.EMPTY_DIRECTORY.value, "pos_score": 20, "neg_score": 0},
    )
    with patch("app.agents.workflow_coordinator.discover_site", return_value=empty_profile), \
         patch("app.agents.universal_scraper.discover_site", return_value=empty_profile):
        res_empty = WorkflowCoordinator("https://example.com/exhibitors").run()
    assert res_empty.success is False
    assert res_empty.fallback_reason == "The page was accessible, but we could not identify any exhibitor records."

    # Non-directory page
    non_dir_profile = SiteProfile(
        url="https://example.com/about",
        is_html=True,
        initial_content="<html><body><h1>About Our Conference</h1></body></html>",
        access_verification={"status": AccessStatus.ACCESSIBLE.value, "is_accessible": True},
        page_verification={"status": PageVerificationStatus.NON_DIRECTORY_PAGE.value, "pos_score": 0, "neg_score": 40},
    )
    with patch("app.agents.workflow_coordinator.discover_site", return_value=non_dir_profile), \
         patch("app.agents.universal_scraper.discover_site", return_value=non_dir_profile):
        res_non = WorkflowCoordinator("https://example.com/about").run()
    assert res_non.success is False
    assert res_non.fallback_reason == "This page does not appear to contain an exhibitor directory. Please submit the exhibitor listing page."


def test_e2e_restricted_and_captcha_messages():
    for status, msg in [
        (AccessStatus.ACCESS_FORBIDDEN.value, "This website restricted automated access, so we could not retrieve its exhibitor information."),
        (AccessStatus.CAPTCHA_CHALLENGE.value, "The website requires a verification step that prevents automated extraction."),
    ]:
        prof = SiteProfile(
            url="https://example.com/exhibitors",
            is_html=True,
            initial_content="<html></html>",
            access_verification={
                "status": status,
                "is_accessible": False,
                "failure_category": FailureCategory.ACCESS_RESTRICTED.value,
                "user_message": msg,
            },
        )
        with patch("app.agents.workflow_coordinator.discover_site", return_value=prof), \
             patch("app.agents.universal_scraper.discover_site", return_value=prof):
            res = WorkflowCoordinator("https://example.com/exhibitors").run()
        assert res.success is False
        assert res.observability["stage_diagnostics"]["primary_failure_category"] == FailureCategory.ACCESS_RESTRICTED.value
        assert res.fallback_reason == msg


def test_e2e_dedup_missing_ids_and_same_name_different_booths():
    # Missing IDs with same detail_url still deduplicate & merge complementary fields
    u1, d1 = deduplicate_with_stats([
        ExhibitorRecord(company_name="Optics Lab", detail_url="https://example.com/exh/1", website="https://optics.com", source_url="https://example.com"),
        ExhibitorRecord(company_name="Optics Lab", detail_url="https://example.com/exh/1", booth="B-12", source_url="https://example.com"),
    ])
    assert len(u1) == 1 and d1 == 1
    assert u1[0].booth == "B-12" and u1[0].website == "https://optics.com"

    # Same name but different booths remain distinct exhibitors
    u2, d2 = deduplicate_with_stats([
        ExhibitorRecord(company_name="Regional Co", booth="H1-10", source_url="https://example.com"),
        ExhibitorRecord(company_name="Regional Co", booth="H2-20", source_url="https://example.com"),
    ])
    assert len(u2) == 2 and d2 == 0


def test_e2e_html_pagination_max_records_reports_partial(monkeypatch):
    p1 = (
        '<html><body>'
        '<div class="exhibitor-card"><h2>Alpha Co</h2><span>Booth A-1</span></div>'
        '<div class="exhibitor-card"><h2>Beta Co</h2><span>Booth A-2</span></div>'
        '<a href="https://example.com/exhibitors?page=2">Next</a>'
        '</body></html>'
    )
    p2 = (
        '<html><body>'
        '<div class="exhibitor-card"><h2>Gamma Co</h2><span>Booth A-3</span></div>'
        '<div class="exhibitor-card"><h2>Delta Co</h2><span>Booth A-4</span></div>'
        '<a href="https://example.com/exhibitors?page=3">Next</a>'
        '</body></html>'
    )

    class MockResp:
        def __init__(self, text):
            self.text = text
            self.ok = True
            self.status_code = 200

    prof = SiteProfile(
        url="https://example.com/exhibitors",
        is_html=True,
        initial_content=p1,
        has_pagination=True,
        pagination_signals=[{"type": "link_parameter", "parameter": "page", "total_pages": 5}],
        access_verification={"status": AccessStatus.ACCESSIBLE.value, "is_accessible": True},
        page_verification={"status": PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY.value, "pos_score": 50, "neg_score": 0},
    )
    monkeypatch.setattr("app.extraction.pagination_executor.requests.get", lambda url, **kw: MockResp(p2))
    with patch("app.agents.workflow_coordinator.discover_site", return_value=prof), \
         patch("app.agents.universal_scraper.discover_site", return_value=prof):
        res = WorkflowCoordinator(
            "https://example.com/exhibitors",
            budget=ScrapeBudget(max_records=3, max_pages=5),
        ).run()

    assert res.success is True
    assert len(res.records) == 3
    assert res.quality_status == "PARTIAL"
