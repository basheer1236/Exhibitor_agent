"""
Phase 4 Tests — Pagination & Truncation Integrity (4A), Bounded REVIEW-Prioritized
Detail Enrichment (4B), and Safe Deduplication & Field Preservation (4C).
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from app.agents.workflow_coordinator import WorkflowCoordinator, legacy_to_adaptive
from app.core.budget import DataRequestBudget, DualTrackBudget
from app.core.contracts import CandidateProvenance, EvidenceTier
from app.discovery.api_surface import EndpointCandidate
from app.discovery.http import HTTPTimeoutError
from app.extraction.api_pagination_adaptive import (
    AdaptiveAPIPaginator,
    PaginationStatus,
    PaginationStyle,
)
from app.extraction.deduplicator import deduplicate_with_stats
from app.extraction.detail_enricher import enrich_records
from app.models.exhibitor import ExhibitorRecord
from app.models.extraction_quality import QualityStatus
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.models.site_profile import SiteProfile


def _mock_json_resp(status_code: int, payload):
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = status_code == 200
    resp.json.return_value = payload
    return resp


# ==============================================================================
# Stage 4A — Pagination & Truncation Integrity
# ==============================================================================


def test_4a_max_records_without_completion_evidence_halts_as_budget_exhausted():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=3, max_pages=10)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        return_value=_mock_json_resp(200, {"items": [{"name": "C3"}, {"name": "C4"}]}),
    ):
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}, {"name": "C2"}],
        )
    assert res.status == PaginationStatus.HALTED_BUDGET_EXHAUSTED
    assert res.termination_reason == "MAX_RECORDS_REACHED"
    assert len(res.records) == 3


def test_4a_max_records_with_reliable_total_count_marks_complete():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=4, max_pages=10)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        return_value=_mock_json_resp(200, {"items": [{"name": "C3"}, {"name": "C4"}], "total": 4}),
    ):
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}, {"name": "C2"}],
            initial_payload={"items": [{"name": "C1"}, {"name": "C2"}], "total": 4},
        )
    assert res.status == PaginationStatus.COMPLETED_END_OF_COLLECTION
    assert len(res.records) == 4
    assert res.expected_total == 4


def test_4a_empty_terminal_page_marks_complete():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=50, max_pages=10)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        return_value=_mock_json_resp(200, {"items": []}),
    ):
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}],
        )
    assert res.status == PaginationStatus.COMPLETED_END_OF_COLLECTION
    assert res.termination_reason == "END_OF_COLLECTION_REACHED"


def test_4a_explicit_has_more_false_completes_naturally_even_at_max_pages():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=50, max_pages=2)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        return_value=_mock_json_resp(200, {"items": [{"name": "C2"}], "has_more": False}),
    ):
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}],
        )
    assert res.status == PaginationStatus.COMPLETED_END_OF_COLLECTION


def test_4a_max_pages_reached_before_total_halts_page_limit():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=100, max_pages=2)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        return_value=_mock_json_resp(200, {"items": [{"name": "C2"}], "total": 20, "has_more": True}),
    ):
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}],
        )
    assert res.status == PaginationStatus.HALTED_PAGE_LIMIT
    assert res.expected_total == 20


def test_4a_request_budget_exhaustion_halts_cleanly():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(
        max_records=100,
        max_pages=10,
        data_track=DataRequestBudget(max_data_requests=1),
    )
    budget.record_data_request()  # consume the 1 allowed request
    res = paginator.paginate(
        endpoint_url="https://api.example.com/list?page=1",
        style=PaginationStyle.PAGE_NUMBER,
        budget=budget,
        initial_records=[{"name": "C1"}],
    )
    assert res.status == PaginationStatus.HALTED_BUDGET_EXHAUSTED
    assert len(res.records) == 1


def test_4a_http_429_halts_without_retries_and_preserves_partial_records():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=100, max_pages=10)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        return_value=_mock_json_resp(429, {}),
    ) as mock_fetch:
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}],
        )
    assert mock_fetch.call_count == 1
    assert res.status == PaginationStatus.HALTED_RATE_LIMITED
    assert len(res.records) == 1


def test_4a_transport_failure_preserves_partial_records():
    paginator = AdaptiveAPIPaginator("https://example.com/exhibitors")
    budget = DualTrackBudget(max_records=100, max_pages=10)
    with patch(
        "app.extraction.api_pagination_adaptive.fetch_url",
        side_effect=HTTPTimeoutError("timed out"),
    ):
        res = paginator.paginate(
            endpoint_url="https://api.example.com/list?page=1",
            style=PaginationStyle.PAGE_NUMBER,
            budget=budget,
            initial_records=[{"name": "C1"}],
        )
    assert res.status == PaginationStatus.HALTED_TRANSPORT_ERROR
    assert len(res.records) == 1


def test_4a_coordinator_propagates_api_truncation_to_partial_quality():
    coord = WorkflowCoordinator(
        url="https://example.com/exhibitors",
        budget=ScrapeBudget(max_records=2, max_pages=10),
    )
    profile = SiteProfile(url="https://example.com/exhibitors", is_html=True, initial_content="<html></html>")
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))

    cand = EndpointCandidate(url="https://api.example.com/exhibitors", source="script")
    v_res = MagicMock(
        endpoint="https://api.example.com/exhibitors",
        is_verified=True,
        records_count=2,
        sample_records=[{"name": "Alpha Corp"}, {"name": "Beta Corp"}],
        records_sample=None,
        payload=None,
    )
    with (
        patch("app.discovery.api_surface.APISurfaceScanner.scan", return_value=[cand]),
        patch("app.discovery.api_verifier.CollectionVerifier.verify_endpoint", return_value=v_res),
        patch(
            "app.extraction.api_pagination_adaptive.fetch_url",
            return_value=_mock_json_resp(200, {"items": [{"name": "Gamma Corp"}], "total": 10}),
        ),
    ):
        found = coord._run_phase_2(profile, res)
    assert found is True
    assert coord.budget_limited is True

    coord._run_phase_4(res, profile=profile, expected_total=getattr(coord, "api_expected_total", None))
    assert res.quality is not None
    assert res.quality.quality_status == QualityStatus.PARTIAL
    assert len(res.records) == 2


# ==============================================================================
# Stage 4B — Bounded, REVIEW-Prioritized Detail Enrichment
# ==============================================================================


def test_4b_enrichment_disabled_by_default_makes_zero_detail_requests():
    budget = ScrapeBudget(max_records=10)
    assert budget.enrich_details is False
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=budget)
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Detail Only Co",
                detail_url="https://example.com/exhibitor/detail-only",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    with patch("app.agents.workflow_coordinator.enrich_records") as mock_enrich:
        coord._run_phase_4(res, profile=None, expected_total=1)
    assert not mock_enrich.called
    assert len(res.records) == 0
    assert len(coord.observability["review_records"]) == 1


def test_4b_review_candidates_prioritized_before_keep_and_order_preserved():
    budget = ScrapeBudget(max_records=20, enrich_details=True, max_detail_requests=2)
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=budget)

    # Put 2 KEEP records BEFORE 2 REVIEW records to prove priority reordering works
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Keep Co 1",
                booth="K-1",
                detail_url="https://example.com/exhibitor/k1",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Keep Co 2",
                booth="K-2",
                detail_url="https://example.com/exhibitor/k2",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Review Co 1",
                detail_url="https://example.com/exhibitor/r1",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Review Co 2",
                detail_url="https://example.com/exhibitor/r2",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        ),
    ]

    enriched_order = []

    def fake_enrich(records, budget=None, current_requests=0, max_enrich=None):
        count = 0
        for r in records[: max_enrich or len(records)]:
            enriched_order.append(r.company_name)
            r.booth = r.booth or f"E-{count + 1}"
            count += 1
        return records, count

    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    with patch("app.agents.workflow_coordinator.enrich_records", side_effect=fake_enrich):
        coord._run_phase_4(res, profile=None, expected_total=4)

    assert enriched_order == ["Review Co 1", "Review Co 2"]
    assert [r.company_name for r in res.records] == ["Keep Co 1", "Keep Co 2", "Review Co 1", "Review Co 2"]
    assert len(coord.observability["review_records"]) == 0


def test_4b_inaccessible_detail_page_leaves_candidate_in_review():
    budget = ScrapeBudget(max_records=10, enrich_details=True, max_detail_requests=2)
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=budget)
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Unreachable Co",
                detail_url="https://example.com/exhibitor/404",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        )
    ]

    def fail_enrich(records, budget=None, current_requests=0, max_enrich=None):
        return records, 1

    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    with patch("app.agents.workflow_coordinator.enrich_records", side_effect=fail_enrich):
        coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 0
    assert len(coord.observability["review_records"]) == 1
    assert coord.observability["review_records"][0]["status"] == "PENDING_REVIEW"


def test_4b_duplicate_detail_urls_reuse_cache_and_respect_budget():
    r1 = ExhibitorRecord(company_name="Cache Co 1", detail_url="https://example.com/exhibitor/shared", source_url="https://example.com")
    r2 = ExhibitorRecord(company_name="Cache Co 2", detail_url="https://example.com/exhibitor/shared", source_url="https://example.com")
    r3 = ExhibitorRecord(company_name="Third Co", detail_url="https://example.com/exhibitor/other", source_url="https://example.com")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.ok = True
    mock_resp.text = "<html><body><h1>Shared Co</h1><p>Booth Z-9</p></body></html>"

    with patch("app.extraction.detail_enricher.fetch_url", return_value=mock_resp) as mock_fetch:
        _, reqs = enrich_records([r1, r2, r3], budget=ScrapeBudget(max_requests=10), current_requests=0, max_enrich=1)

    assert mock_fetch.call_count == 1
    assert reqs == 1


# ==============================================================================
# Stage 4C — Safe Deduplication & Complementary Field Preservation
# ==============================================================================


def test_4c_dedup_merges_complementary_fields_without_overwriting():
    api_rec = ExhibitorRecord(
        exhibitor_id="EXH-100",
        company_name="Fusion Optics",
        website="https://fusionoptics.com",
        emails=["sales@fusionoptics.com"],
        category=["Optics"],
        source_url="https://api.example.com",
    )
    dom_rec = ExhibitorRecord(
        exhibitor_id="EXH-100",
        company_name="Fusion Optics",
        booth="A-42",
        hall="Hall 2",
        email="info@fusionoptics.com",
        emails=["sales@fusionoptics.com", "support@fusionoptics.com"],
        phone="+1-555-0100",
        description="Laser components",
        category=["Optics", "Lasers"],
        source_url="https://example.com",
    )
    unique, dups = deduplicate_with_stats([api_rec, dom_rec])
    assert len(unique) == 1
    assert dups == 1
    kept = unique[0]
    assert kept.website == "https://fusionoptics.com"
    assert kept.booth == "A-42"
    assert kept.hall == "Hall 2"
    assert kept.email == "info@fusionoptics.com"
    assert kept.phone == "+1-555-0100"
    assert kept.description == "Laser components"
    assert kept.emails == ["sales@fusionoptics.com", "support@fusionoptics.com"]
    assert kept.category == ["Optics", "Lasers"]


def test_4c_same_name_with_conflicting_booths_remains_separate():
    r1 = ExhibitorRecord(company_name="Apex Systems", booth="A-10", source_url="https://example.com")
    r2 = ExhibitorRecord(company_name="Apex Systems", booth="B-20", source_url="https://example.com")
    unique, dups = deduplicate_with_stats([r1, r2])
    assert len(unique) == 2
    assert dups == 0
    assert {r.booth for r in unique} == {"A-10", "B-20"}


def test_4c_same_name_with_different_detail_urls_or_ids_remains_separate():
    u1, d1 = deduplicate_with_stats([
        ExhibitorRecord(company_name="Delta Corp", detail_url="https://example.com/exh/1", source_url="https://example.com"),
        ExhibitorRecord(company_name="Delta Corp", detail_url="https://example.com/exh/2", source_url="https://example.com"),
    ])
    assert len(u1) == 2 and d1 == 0

    u2, d2 = deduplicate_with_stats([
        ExhibitorRecord(exhibitor_id="1", company_name="Delta Corp", source_url="https://example.com"),
        ExhibitorRecord(exhibitor_id="2", company_name="Delta Corp", source_url="https://example.com"),
    ])
    assert len(u2) == 2 and d2 == 0


def test_4c_conflicting_non_empty_booth_on_same_id_retains_target():
    r1 = ExhibitorRecord(exhibitor_id="E-1", company_name="Target Co", booth="A-1", source_url="https://api.example.com")
    r2 = ExhibitorRecord(exhibitor_id="E-1", company_name="Target Co", booth="Z-9", hall="H1", source_url="https://example.com")
    unique, dups = deduplicate_with_stats([r1, r2])
    assert len(unique) == 1
    assert dups == 1
    assert unique[0].booth == "A-1"
    assert unique[0].hall == "H1"


def test_4c_cross_namespace_reconciliation_preserves_fields_and_verified_api():
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    coord.api_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Nova Laser",
                website="https://novalaser.com",
                detail_url="https://example.com/exhibitor/nova",
                source_url="https://api.example.com",
            ),
            "https://api.example.com",
            EvidenceTier.TIER_1_VERIFIED_API,
        )
    ]
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Nova Laser",
                booth="C-33",
                detail_url="https://example.com/exhibitor/nova",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 1
    assert res.records[0].website == "https://novalaser.com"
    assert res.records[0].booth == "C-33"
    assert res.quality.verified_exhibitor_count == 1


def test_region_country_and_privacy_exemption_labels_rejected():
    """Consent/region labels (USA, Europe, Rest of World, DUAA exemptions) are rejected even with verified API."""
    from app.quality.classifier import classify_exhibitor_candidate

    for label in ("USA", "Rest of World", "Europe", "United Kingdom (DUAA exemptions)"):
        res = classify_exhibitor_candidate(
            name=label,
            source_url="https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html#/",
            is_verified_api=True,
        )
        assert res.action == "REJECT", f"Expected REJECT for {label!r}, got {res.action}"


def test_collection_verifier_rejects_consent_cookie_payload():
    """CollectionVerifier rejects OneTrust/cookie-consent payloads lacking exhibitor business attributes."""
    from app.discovery.api_verifier import CollectionVerifier

    verifier = CollectionVerifier()
    consent_items = [
        {"name": "USA", "consent": True},
        {"name": "Europe", "gdpr": True},
        {"name": "United Kingdom (DUAA exemptions)", "duaa": True},
    ]
    assert verifier._is_valid_exhibitor_collection(consent_items) is False
