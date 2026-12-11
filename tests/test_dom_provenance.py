"""
Unit & Integration Tests for Phase 2 DOM Context & Extraction Provenance.
"""

from unittest.mock import patch

from app.agents.workflow_coordinator import WorkflowCoordinator, legacy_to_adaptive
from app.core.contracts import CandidateProvenance, EvidenceTier, sanitize_endpoint_url
from app.discovery.api_verifier import CollectionVerifier
from app.extraction.api_mapper import APIRecordMapper
from app.extraction.html_records import extract_html_records, extract_html_records_with_context
from app.extraction.reconciliation import ReconciliationEngine
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.site_profile import SiteProfile


def test_same_company_in_exhibitor_table_and_sponsor_carousel_classified_independently():
    """
    Candidate A: Acme Corp in sponsor-carousel (no booth) -> REJECTED.
    Candidate B: Acme Corp in exhibitor <tr> (Booth B-12) -> KEPT.
    Candidate A appearing first must NOT cause Candidate B to be rejected.
    """
    coord = WorkflowCoordinator(
        url="https://example.com/exhibitors",
        budget=ScrapeBudget(max_requests=5, enrich_details=False),
    )

    sponsor_rec = ExhibitorRecord(company_name="Acme Corp", source_url="https://example.com/exhibitors")
    sponsor_prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_CARD",
        container_tag="div",
        container_classes=["sponsor-carousel", "platinum-sponsor"],
        surrounding_text="Platinum Sponsor Acme Corp",
    )

    exhibitor_rec = ExhibitorRecord(company_name="Acme Corp", booth="B-12", source_url="https://example.com/exhibitors")
    exhibitor_prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_TABLE",
        container_tag="tr",
        table_headers=["Company", "Booth"],
        row_index=0,
    )

    coord.static_records = [
        legacy_to_adaptive(sponsor_rec, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=sponsor_prov),
        legacy_to_adaptive(exhibitor_rec, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=exhibitor_prov),
    ]

    profile = SiteProfile(url="https://example.com/exhibitors", status_code=200, is_html=True, initial_content="<html></html>")
    from datetime import datetime, timezone
    from app.models.scrape_result import ScrapeResult
    result = ScrapeResult(source_url=coord.original_url, final_url=coord.original_url, started_at=datetime.now(timezone.utc))
    coord._run_phase_4(result, profile, None)

    assert len(result.records) == 1
    assert result.records[0].company_name == "Acme Corp"
    assert result.records[0].booth == "B-12"
    assert len(result.rejected_records) == 1
    assert result.rejected_records[0]["classification"]["candidate_id"] == sponsor_prov.candidate_id


def test_same_company_across_pagination_pages_retains_page_provenance():
    html_p1 = "<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td>Delta Chem Ltd</td><td>A1</td></tr></tbody></table></body></html>"
    html_p2 = "<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td>Delta Chem Ltd</td><td>A2</td></tr></tbody></table></body></html>"

    recs1, provs1 = extract_html_records_with_context(html_p1, "https://example.com/exhibitors?page=1", pagination_page=1)
    recs2, provs2 = extract_html_records_with_context(html_p2, "https://example.com/exhibitors?page=2", pagination_page=2)

    assert len(recs1) == 1 and provs1[0].pagination_page == 1
    assert len(recs2) == 1 and provs2[0].pagination_page == 2
    assert provs1[0].candidate_id != provs2[0].candidate_id


def test_same_company_static_html_and_verified_api_reconciliation_preserves_provenance():
    api_rec = ExhibitorRecord(company_name="Siemens AG", booth="H1-10", website="https://siemens.com", source_url="https://example.com/api/exhibitors")
    api_prov = CandidateProvenance(
        source_url="https://example.com/api/exhibitors",
        extraction_method="API",
        api_endpoint="https://example.com/api/exhibitors",
        is_verified_api=True,
    )
    dom_rec = ExhibitorRecord(company_name="Siemens AG", booth="H1-10", source_url="https://example.com/exhibitors")
    dom_prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_TABLE",
        container_tag="tr",
        table_headers=["Company", "Booth"],
    )

    a_api = legacy_to_adaptive(api_rec, "https://example.com/api/exhibitors", EvidenceTier.TIER_1_VERIFIED_API, provenance_context=api_prov)
    a_dom = legacy_to_adaptive(dom_rec, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=dom_prov)

    groups = ReconciliationEngine().reconcile_sources(primary_records=[a_api], secondary_records=[a_dom])
    assert len(groups) == 1
    merged_prov = groups[0].record.provenance_context
    assert merged_prov is not None
    assert merged_prov.candidate_id == api_prov.candidate_id
    assert merged_prov.is_verified_api is True
    assert len(merged_prov.merged_from) == 1
    assert merged_prov.merged_from[0].candidate_id == dom_prov.candidate_id
    assert merged_prov.merged_from[0].extraction_method == "HTML_TABLE"


def test_same_company_different_dom_containers_and_speaker_vs_exhibitor():
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_requests=5, enrich_details=False))

    speaker_rec = ExhibitorRecord(company_name="Dr. John Smith", source_url="https://example.com/exhibitors")
    speaker_prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_CARD",
        container_tag="div",
        container_classes=["speaker-card", "keynote-speaker"],
        surrounding_text="Keynote Speaker at Tech Summit",
    )
    exhibitor_rec = ExhibitorRecord(company_name="John Smith Instruments Pvt Ltd", booth="C-04", source_url="https://example.com/exhibitors")
    exhibitor_prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_CARD",
        container_tag="div",
        container_classes=["exhibitor-card"],
        surrounding_text="Booth C-04",
    )

    coord.static_records = [
        legacy_to_adaptive(speaker_rec, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=speaker_prov),
        legacy_to_adaptive(exhibitor_rec, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=exhibitor_prov),
    ]
    profile = SiteProfile(url="https://example.com/exhibitors", status_code=200, is_html=True, initial_content="<html></html>")
    from datetime import datetime, timezone
    from app.models.scrape_result import ScrapeResult
    result = ScrapeResult(source_url=coord.original_url, final_url=coord.original_url, started_at=datetime.now(timezone.utc))
    coord._run_phase_4(result, profile, None)

    assert [r.company_name for r in result.records] == ["John Smith Instruments Pvt Ltd"]
    assert len(result.rejected_records) == 1
    assert result.rejected_records[0]["company_name"] == "Dr. John Smith"


def test_api_record_without_dom_context_defaults_safely():
    mapper = APIRecordMapper(source_url="https://example.com/api/exhibitors", is_verified_api=True, extraction_method="API")
    adap = mapper.map_record({"company_name": "Alpha Robotics Pvt Ltd", "booth": "D-11"})
    assert adap is not None
    assert adap.provenance_context is not None
    assert adap.provenance_context.container_tag is None
    assert adap.provenance_context.container_classes == []
    assert adap.provenance_context.is_verified_api is True


def test_modal_extraction_retains_parent_exhibitor_context():
    parent_prov = CandidateProvenance(source_url="https://example.com/exhibitors", extraction_method="HTML_CARD")
    modal_prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="MODAL",
        modal_parent_candidate_id=parent_prov.candidate_id,
        modal_context="Company Profile: Alpha Robotics Pvt Ltd, Booth D-11",
    )
    assert modal_prov.modal_parent_candidate_id == parent_prov.candidate_id
    assert "Alpha Robotics" in (modal_prov.modal_context or "")


def test_candidate_uuid_survives_copy_and_model_copy():
    prov = CandidateProvenance(source_url="https://example.com", extraction_method="HTML_TABLE")
    rec = ExhibitorRecord(company_name="Beta Corp", booth="E-1", source_url="https://example.com")
    adap = legacy_to_adaptive(rec, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=prov)
    copied = adap.model_copy(deep=True)
    assert copied.provenance_context is not None
    assert copied.provenance_context.candidate_id == prov.candidate_id
    # ExhibitorRecord still strictly 19 fields
    assert len(ExhibitorRecord.model_fields) == 19


def test_cdp_interception_without_api_verification_sets_false_and_verified_sets_true():
    # Telemetry/nav payload -> NOT verified
    nav_items = [{"label": "A", "count": 5}, {"label": "B", "count": 3}]
    assert CollectionVerifier()._is_valid_exhibitor_collection(nav_items) is False
    unverified_mapper = APIRecordMapper(source_url="https://example.com/cdp", is_verified_api=False, extraction_method="CDP_API")
    assert unverified_mapper.is_verified_api is False

    # Genuine exhibitor collection -> verified
    valid_items = [
        {"company_name": "Alpha Solutions Pvt Ltd", "booth": "A1"},
        {"company_name": "Beta Engineering Inc", "booth": "A2"},
    ]
    assert CollectionVerifier()._is_valid_exhibitor_collection(valid_items) is True
    verified_mapper = APIRecordMapper(source_url="https://example.com/api/exhibitors", is_verified_api=True, extraction_method="CDP_API")
    mapped = verified_mapper.map_record(valid_items[0])
    assert mapped is not None
    assert mapped.provenance_context is not None
    assert mapped.provenance_context.is_verified_api is True


def test_sensitive_api_query_params_and_userinfo_redacted():
    raw_url = "https://user:secretpass@api.example.com/exhibitors?page=1&token=abc123&apikey=xyz&secret=999"
    clean = sanitize_endpoint_url(raw_url)
    assert clean is not None
    assert "user:secretpass" not in clean
    assert "abc123" not in clean
    assert "xyz" not in clean
    assert "999" not in clean
    assert "page=1" in clean
    assert "REDACTED" in clean


def test_extract_html_records_public_signature_and_behavior_unchanged():
    html = """
    <html><body>
      <table>
        <thead><tr><th>Company Name</th><th>Booth No.</th></tr></thead>
        <tbody>
          <tr><td>Alpha Chem Pvt Ltd</td><td>B01</td></tr>
          <tr><td>Beta Pharma Ltd</td><td>B02</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    recs = extract_html_records(html, "https://example.com/exhibitors")
    assert len(recs) == 2
    assert isinstance(recs[0], ExhibitorRecord)
    recs_ctx, provs = extract_html_records_with_context(html, "https://example.com/exhibitors")
    assert len(recs_ctx) == 2 and len(provs) == 2
    assert provs[0].container_tag == "tr"
    assert "Company Name" in provs[0].table_headers


def test_phase1_and_phase2_pagination_loops_propagate_page_numbers():
    from app.agents.strategy_arbiter import ArbitrationDecision
    from app.models.scrape_result import ScrapeResult
    from datetime import datetime, timezone

    # 1. Phase 1 HTML pagination (page 1 + page 2)
    html_p1 = "<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td>Alpha Chem Pvt Ltd</td><td>A1</td></tr></tbody></table></body></html>"
    html_p2 = "<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td>Beta Chem Pvt Ltd</td><td>A2</td></tr></tbody></table></body></html>"

    profile_html = SiteProfile(
        url="https://example.com/exhibitors?page=1",
        status_code=200,
        is_html=True,
        initial_content=html_p1,
        has_pagination=True,
        pagination_signals=[{"parameter": "page", "total_pages": 2}],
    )
    coord1 = WorkflowCoordinator(url="https://example.com/exhibitors?page=1", budget=ScrapeBudget(max_requests=10, max_pages=3, enrich_details=False))
    res1 = ScrapeResult(source_url=coord1.original_url, final_url=coord1.original_url, started_at=datetime.now(timezone.utc))

    with patch("app.discovery.site.discover_site", return_value=profile_html), \
         patch("app.agents.universal_scraper.discover_site", return_value=profile_html), \
         patch("app.agents.workflow_coordinator.fetch_pages", return_value=[{"url": "https://example.com/exhibitors?page=2", "content": html_p2, "page": 2}]):
        coord1._run_phase_1(res1)

    p1_pages = {str(r.company_name.value): r.provenance_context.pagination_page for r in coord1.static_records}
    assert p1_pages["Alpha Chem Pvt Ltd"] == 1
    assert p1_pages["Beta Chem Pvt Ltd"] == 2
    assert coord1.static_records[1].provenance_context.to_summary().pagination_page == 2

    # 2. Phase 2 API pagination (page 1 + page 2)
    coord2 = WorkflowCoordinator(url="https://example.com/api/exhibitors", budget=ScrapeBudget(max_requests=10, max_pages=3, enrich_details=False))
    res2 = ScrapeResult(source_url=coord2.original_url, final_url=coord2.original_url, started_at=datetime.now(timezone.utc))
    profile_api = SiteProfile(
        url="https://example.com/api/exhibitors",
        status_code=200,
        is_json=True,
        initial_content='{"data": [{"company_name": "Gamma API Ltd", "booth": "G1"}]}',
    )
    with patch("app.agents.universal_scraper.extract_api_records", side_effect=[
        [ExhibitorRecord(company_name="Gamma API Ltd", booth="G1", source_url=profile_api.url)],
        [ExhibitorRecord(company_name="Delta API Ltd", booth="G2", source_url=profile_api.url)],
    ]), patch("app.agents.universal_scraper.determine_api_pagination", return_value={"parameter": "page", "step": 1, "start_page": 2, "total_pages": 2}), \
        patch("app.agents.universal_scraper.fetch_api_pages", return_value=[{"valid_json": True, "payload": {"data": []}, "page_number": 2, "url": "https://example.com/api/exhibitors?page=2"}]):
        coord2._run_phase_2(profile_api, res2)

    api_pages = {str(r.company_name.value): r.provenance_context.pagination_page for r in coord2.api_records}
    assert api_pages["Gamma API Ltd"] == 1
    assert api_pages["Delta API Ltd"] == 2


def test_phase3_modal_exploration_links_parent_uuid_and_bounds_context():
    from unittest.mock import MagicMock
    from datetime import datetime, timezone
    from app.agents.strategy_arbiter import ArbitrationDecision
    from app.models.scrape_result import ScrapeResult

    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_requests=5, enrich_details=False))
    parent_rec = ExhibitorRecord(company_name="Alpha Robotics Pvt Ltd", source_url="https://example.com/exhibitors")
    parent_prov = CandidateProvenance(source_url="https://example.com/exhibitors", extraction_method="HTML_CARD")
    coord.static_records = [
        legacy_to_adaptive(parent_rec, "https://example.com/exhibitors", EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=parent_prov)
    ]

    long_text = "Alpha Robotics Pvt Ltd details: " + ("X" * 350)
    mock_modal_data = {
        "Alpha Robotics Pvt Ltd": {"text": long_text, "associations": []},
        "Unmatched Modal Company": {"text": "Standalone modal details", "associations": []},
    }

    mock_page = MagicMock()
    mock_page.url = "https://example.com/exhibitors"
    mock_context = MagicMock()
    mock_context.new_page.return_value = mock_page
    mock_browser = MagicMock()
    mock_browser.new_context.return_value = mock_context
    mock_pw_inst = MagicMock()
    mock_pw_inst.chromium.launch.return_value = mock_browser
    mock_pw_ctx = MagicMock()
    mock_pw_ctx.start.return_value = mock_pw_inst

    mock_proxy = MagicMock()
    mock_proxy.proxy_url = "http://127.0.0.1:9999"
    mock_proxy.get_playwright_proxy_config.return_value = {"server": "http://127.0.0.1:9999"}

    res = ScrapeResult(source_url=coord.original_url, final_url=coord.original_url, started_at=datetime.now(timezone.utc))
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw_ctx), \
         patch("app.agents.workflow_coordinator.EgressProxyServer", return_value=mock_proxy), \
         patch("app.agents.workflow_coordinator.configure_browser_context"), \
         patch("app.agents.workflow_coordinator.setup_websocket_restrictions"), \
         patch("app.agents.workflow_coordinator.AdaptiveCDPInterceptor"), \
         patch("app.agents.workflow_coordinator.ModalDetailController.explore_modals", return_value=mock_modal_data):
        coord._run_phase_3(res, ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED)

    by_name = {str(r.company_name.value): r.provenance_context for r in coord.browser_records}
    matched_prov = by_name["Alpha Robotics Pvt Ltd"]
    assert matched_prov.extraction_method == "MODAL"
    assert matched_prov.modal_parent_candidate_id == parent_prov.candidate_id
    assert matched_prov.modal_context is not None and len(matched_prov.modal_context) <= 300

    unmatched_prov = by_name["Unmatched Modal Company"]
    assert unmatched_prov.modal_parent_candidate_id is None
