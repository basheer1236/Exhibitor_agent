"""
Unit & Integration Tests for Phase 1 Access & Exhibitor Directory Page Verification.
"""

from unittest.mock import patch

from app.agents.workflow_coordinator import WorkflowCoordinator
from app.core.diagnostics import ExecutionStatus, FailureCategory
from app.discovery.http import HTTPStatusError
from app.discovery.page_verifier import (
    AccessStatus,
    PageVerificationStatus,
    classify_http_status_error,
    verify_directory_page,
    verify_page_access,
)
from app.models.scrape_budget import ScrapeBudget
from app.models.site_profile import SiteProfile


def test_http_access_status_classification():
    r401 = classify_http_status_error(401)
    assert r401 is not None
    assert r401.status == AccessStatus.AUTH_REQUIRED
    assert r401.failure_category == FailureCategory.ACCESS_RESTRICTED
    assert r401.retry_eligible is False

    r403 = classify_http_status_error(403)
    assert r403 is not None
    assert r403.status == AccessStatus.ACCESS_FORBIDDEN
    assert r403.failure_category == FailureCategory.ACCESS_RESTRICTED
    assert r403.retry_eligible is False

    r429 = classify_http_status_error(429)
    assert r429 is not None
    assert r429.status == AccessStatus.RATE_LIMITED
    assert r429.failure_category == FailureCategory.ACCESS_RESTRICTED
    assert r429.retry_eligible is True

    assert classify_http_status_error(500) is None


def test_captcha_challenge_detection_on_200_html():
    captcha_html = """
    <html><head><title>Just a moment...</title></head>
    <body><div class="cf-turnstile">Checking your browser before accessing</div></body></html>
    """
    res = verify_page_access(status_code=200, html=captcha_html, url="https://example.com/exhibitors")
    assert res.status == AccessStatus.CAPTCHA_CHALLENGE
    assert res.is_accessible is False
    assert res.failure_category == FailureCategory.ACCESS_RESTRICTED


def test_exhibitors_and_sponsors_heading_with_sponsor_logos_only_is_non_directory():
    html = """
    <html>
      <head><title>Exhibitors & Sponsors - Tech Expo</title></head>
      <body>
        <h1>Exhibitors & Sponsors</h1>
        <p>Thank you to our Platinum Sponsor and Gold Sponsor partners.</p>
        <div class="sponsor-carousel">
          <img src="/logos/sponsor1.png" alt="Sponsor 1" />
          <img src="/logos/sponsor2.png" alt="Sponsor 2" />
          <img src="/logos/sponsor3.png" alt="Sponsor 3" />
        </div>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/sponsors")
    assert res.status == PageVerificationStatus.NON_DIRECTORY_PAGE
    assert res.has_corroborated_structure is False


def test_empty_table_with_generic_analytics_script_is_empty_directory():
    html = """
    <html>
      <head>
        <title>Exhibitor List 2026</title>
        <script src="https://www.googletagmanager.com/gtag/js"></script>
        <script>window.dataLayer = window.dataLayer || [];</script>
      </head>
      <body>
        <h1>Exhibitor List</h1>
        <table>
          <thead><tr><th>Company Name</th><th>Booth No.</th></tr></thead>
          <tbody></tbody>
        </table>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.status == PageVerificationStatus.EMPTY_DIRECTORY
    assert res.has_dynamic_directory_evidence is False


def test_empty_table_with_verified_exhibitor_api_proceeds():
    html = """
    <html>
      <head><title>Exhibitor Directory</title></head>
      <body>
        <h1>Exhibitors</h1>
        <table id="exhibitor-list-table"><tbody></tbody></table>
      </body>
    </html>
    """
    res = verify_directory_page(
        html=html,
        url="https://example.com/exhibitors",
        api_candidates=["https://example.com/get-exhibitors-datatable.php?func=getExhibDt"],
    )
    assert res.status == PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY
    assert res.has_dynamic_directory_evidence is True


def test_unrelated_iframe_does_not_count_as_dynamic_directory_evidence():
    html = """
    <html>
      <head><title>Exhibitors</title></head>
      <body>
        <h1>Exhibitors</h1>
        <iframe src="https://www.google.com/maps/embed?pb=123" title="Venue Map"></iframe>
        <iframe src="https://forms.hubspot.com/register" title="Registration"></iframe>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.has_dynamic_directory_evidence is False
    assert res.status == PageVerificationStatus.EMPTY_DIRECTORY


def test_exhibitor_iframe_qualifies_as_dynamic_directory_evidence():
    html = """
    <html>
      <head><title>Exhibitors</title></head>
      <body>
        <h1>Exhibitors</h1>
        <iframe src="https://directory.expofp.com/exhibitors" title="Exhibitor Directory"></iframe>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.has_dynamic_directory_evidence is True
    assert res.status == PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY


def test_genuine_mixed_exhibitor_and_sponsor_directory_is_valid():
    html = """
    <html>
      <head><title>Exhibitors & Sponsors</title></head>
      <body>
        <h1>Exhibitors & Sponsors</h1>
        <div class="sponsors"><p>Platinum Sponsor: MegaCorp</p></div>
        <table>
          <thead><tr><th>Company</th><th>Booth</th></tr></thead>
          <tbody>
            <tr><td>Alpha Chemicals Pvt Ltd</td><td>A01</td></tr>
            <tr><td>Beta Polymers Ltd</td><td>A02</td></tr>
            <tr><td>Gamma Instruments Inc</td><td>A03</td></tr>
          </tbody>
        </table>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.status == PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY
    assert res.has_corroborated_structure is True


def test_ambiguous_participants_page_returns_requires_review():
    html = """
    <html>
      <head><title>Participants</title></head>
      <body>
        <h1>Participants</h1>
        <div class="grid">
          <div>Acme Corp</div>
          <div>Global Systems</div>
        </div>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/participants")
    assert res.status == PageVerificationStatus.REQUIRES_REVIEW


def test_workflow_coordinator_handles_http_403_and_non_directory_cleanly():
    coord_403 = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_requests=5))
    with patch("app.discovery.site.discover_site", side_effect=HTTPStatusError("HTTP 403 error", status_code=403)), \
         patch("app.agents.universal_scraper.discover_site", side_effect=HTTPStatusError("HTTP 403 error", status_code=403)):
        res_403 = coord_403.run()
    assert res_403.success is False
    diag_403 = res_403.observability["stage_diagnostics"]
    assert diag_403["primary_failure_category"] == FailureCategory.ACCESS_RESTRICTED.value
    assert diag_403["events"][0]["status"] == ExecutionStatus.BLOCKED.value

    non_dir_profile = SiteProfile(
        url="https://example.com/sponsors",
        status_code=200,
        is_html=True,
        initial_content="<html><h1>Our Sponsors</h1></html>",
        access_verification={"status": "ACCESSIBLE", "is_accessible": True},
        page_verification={"status": "NON_DIRECTORY_PAGE", "pos_score": 0, "neg_score": 45},
    )
    coord_non = WorkflowCoordinator(url="https://example.com/sponsors", budget=ScrapeBudget(max_requests=5))
    with patch("app.discovery.site.discover_site", return_value=non_dir_profile), \
         patch("app.agents.universal_scraper.discover_site", return_value=non_dir_profile):
        res_non = coord_non.run()
    assert res_non.success is False
    assert res_non.records == []
    diag_non = res_non.observability["stage_diagnostics"]
    assert diag_non["primary_failure_category"] == FailureCategory.NO_EXHIBITOR_DIRECTORY_DETECTED.value


def test_registration_script_mentioning_exhibitor_without_data_signal_does_not_qualify():
    html = """
    <html>
      <head><title>Exhibitor List</title></head>
      <body>
        <h1>Exhibitor List</h1>
        <table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody></tbody></table>
        <script>
          const registrationAPI = "https://example.com/api/v1/auth/exhibitor-registration";
          function validateExhibitorForm() { return true; }
        </script>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.has_dynamic_directory_evidence is False
    assert res.status == PageVerificationStatus.EMPTY_DIRECTORY


def test_unrelated_ajax_script_does_not_qualify():
    html = """
    <html>
      <head><title>Exhibitor List</title></head>
      <body>
        <h1>Exhibitor List</h1>
        <script>
          $.ajax({ url: "/api/weather", method: "GET" });
          fetch("/api/newsletter/status");
        </script>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.has_dynamic_directory_evidence is False
    assert res.status == PageVerificationStatus.EMPTY_DIRECTORY


def test_genuine_exhibitor_ajax_datatable_script_qualifies():
    html = """
    <html>
      <head><title>Exhibitors</title></head>
      <body>
        <h1>Exhibitors</h1>
        <table id="exhibitor-list-table"><tbody></tbody></table>
        <script>
          $('#exhibitor-list-table').DataTable({
            ajax: { url: "get-exhibitors-datatable.php?func=getExhibDt" }
          });
        </script>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.has_dynamic_directory_evidence is True
    assert res.status == PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY


def test_genuine_exhibitor_embedded_json_array_script_qualifies():
    html = """
    <html>
      <head><title>Exhibitors</title></head>
      <body>
        <h1>Exhibitors</h1>
        <script>
          const exhibitorsData = [{"company_name": "Acme Corp", "booth": "A1"}];
        </script>
      </body>
    </html>
    """
    res = verify_directory_page(html=html, url="https://example.com/exhibitors")
    assert res.has_dynamic_directory_evidence is True
    assert res.status == PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY
