"""
Targeted regression tests for ITS America Real-World Validation Test #1 Defect Corrections (Stages A-E).
"""
from __future__ import annotations

from app.agents.workflow_coordinator import WorkflowCoordinator
from app.core.contracts import (
    AdaptiveExhibitorRecord,
    EvidenceTier,
    FieldProvenance,
)
from app.discovery.api_verifier import CollectionVerifier
from app.extraction.api_records import find_record_collection
from app.extraction.reconciliation import ReconciliationEngine
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.quality.classifier import classify_exhibitor_candidate


def _prov(value, tier=EvidenceTier.TIER_1_VERIFIED_API, method="CDP_API", source_url="https://algolia.net/1/indexes/exhibitors"):
    if value is None:
        return None
    return FieldProvenance(
        value=value,
        evidence_tier=tier,
        extraction_method=method,
        source_url=source_url,
    )


def _adaptive(
    name: str,
    source_url: str,
    tier: EvidenceTier = EvidenceTier.TIER_1_VERIFIED_API,
    method: str = "CDP_API",
    exhibitor_id: str | None = None,
    detail_url: str | None = None,
    booth: str | None = None,
    website: str | None = None,
    description: str | None = None,
    category: list[str] | None = None,
) -> AdaptiveExhibitorRecord:
    return AdaptiveExhibitorRecord(
        company_name=_prov(name, tier=tier, method=method, source_url=source_url),
        source_url=source_url,
        exhibitor_id=exhibitor_id,
        detail_url=detail_url,
        booth=_prov(booth, tier=tier, method=method, source_url=source_url),
        website=_prov(website, tier=tier, method=method, source_url=source_url),
        description=_prov(description, tier=tier, method=method, source_url=source_url),
        category=list(category or []),
    )


# ---------------------------------------------------------------------------
# Stage A: API Configuration False-Positive Filtering
# ---------------------------------------------------------------------------

class TestStageAApiConfigFiltering:
    def test_rejects_salesforce_embedded_service_config_payload(self):
        payload = {
            "theme": [
                {"name": "color", "value": "#0055AA", "font": "Roboto", "background": "#FFFFFF"},
                {"name": "foreground", "value": "#111111", "contrast": "high"},
                {"name": "inputFooterButton", "value": "#222222", "contrastText": "#FFFFFF"},
            ]
        }
        assert CollectionVerifier()._is_valid_exhibitor_collection(payload["theme"]) is False
        assert find_record_collection(payload) == []

    def test_rejects_ui_theme_tokens_without_business_attributes(self):
        items = [
            {"name": "primaryColor", "hex": "#123456", "borderRadius": "4px"},
            {"name": "secondaryColor", "hex": "#654321", "fontSize": "14px"},
        ]
        assert CollectionVerifier()._is_valid_exhibitor_collection(items) is False
        assert find_record_collection({"tokens": items}) == []

    def test_accepts_legitimate_algolia_exhibitor_payload(self):
        payload = {
            "hits": [
                {
                    "objectID": "ex-101",
                    "companyName": "Kapsch TrafficCom",
                    "boothNumber": "1421",
                    "description": "Intelligent transportation systems",
                    "website": "https://www.kapsch.net",
                    "category": ["Tolling", "V2X"],
                },
                {
                    "objectID": "ex-102",
                    "companyName": "Iteris Inc.",
                    "boothNumber": "1505",
                    "description": "Smart mobility infrastructure",
                    "website": "https://www.iteris.com",
                    "category": ["Traffic Management"],
                },
            ]
        }
        assert CollectionVerifier()._is_valid_exhibitor_collection(payload["hits"]) is True
        extracted = find_record_collection(payload)
        assert len(extracted) == 2


# ---------------------------------------------------------------------------
# Stage B: Cross-Source Reconciliation & Deduplication
# ---------------------------------------------------------------------------

class TestStageBCrossSourceReconciliation:
    SUBMITTED_URL = "https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html#/"
    ALGOLIA_URL = "https://xyz-dsn.algolia.net/1/indexes/exhibitors/query"
    DOM_URL = "https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html#/"

    def test_merges_algolia_api_and_dom_record_when_submitted_url_provided(self):
        api_rec = _adaptive(
            "Kapsch TrafficCom",
            source_url=self.ALGOLIA_URL,
            tier=EvidenceTier.TIER_1_VERIFIED_API,
            method="CDP_API",
            exhibitor_id="alg-101",
            booth="1421",
            description="ITS leader",
            category=["Tolling"],
        )
        dom_rec = _adaptive(
            "Kapsch TrafficCom",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            detail_url="https://www.itsamericaevents.com/expo/en-us/exhibitor-details.kapsch.html",
            website="https://www.kapsch.net",
            booth="1421",
        )
        engine = ReconciliationEngine()
        groups = engine.reconcile_sources([api_rec], [dom_rec], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 1
        merged = groups[0].to_legacy_record()
        assert merged.company_name == "Kapsch TrafficCom"
        assert merged.exhibitor_id == "alg-101"
        assert str(merged.detail_url) == "https://www.itsamericaevents.com/expo/en-us/exhibitor-details.kapsch.html"
        assert str(merged.website) == "https://www.kapsch.net"
        assert merged.booth == "1421"
        assert merged.description == "ITS leader"
        assert merged.category == ["Tolling"]

    def test_legacy_behavior_without_submitted_url_keeps_different_hosts_separate(self):
        api_rec = _adaptive("Kapsch TrafficCom", source_url=self.ALGOLIA_URL, booth="1421")
        dom_rec = _adaptive(
            "Kapsch TrafficCom",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            booth="1421",
        )
        groups = ReconciliationEngine().reconcile_sources([api_rec], [dom_rec])
        assert len(groups) == 2

    def test_does_not_merge_ambiguous_duplicate_names_in_primary(self):
        p1 = _adaptive("Acme Corp", source_url=self.ALGOLIA_URL, booth="101")
        p2 = _adaptive("Acme Corp", source_url=self.ALGOLIA_URL, booth="102")
        s1 = _adaptive(
            "Acme Corp",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            booth="101",
        )
        groups = ReconciliationEngine().reconcile_sources([p1, p2], [s1], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 3

    def test_does_not_merge_ambiguous_duplicate_names_in_secondary(self):
        p1 = _adaptive("Acme Corp", source_url=self.ALGOLIA_URL, booth="101")
        s1 = _adaptive(
            "Acme Corp",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            booth="101",
        )
        s2 = _adaptive(
            "Acme Corp",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            booth="102",
        )
        groups = ReconciliationEngine().reconcile_sources([p1], [s1, s2], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 3

    def test_does_not_merge_conflicting_exhibitor_ids(self):
        p1 = _adaptive("Iteris", source_url=self.ALGOLIA_URL, exhibitor_id="ID-1", booth="200")
        s1 = _adaptive(
            "Iteris",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            exhibitor_id="ID-2",
            booth="200",
        )
        groups = ReconciliationEngine().reconcile_sources([p1], [s1], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 2

    def test_does_not_merge_conflicting_booths(self):
        p1 = _adaptive("Iteris", source_url=self.ALGOLIA_URL, booth="200")
        s1 = _adaptive(
            "Iteris",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            booth="999",
        )
        groups = ReconciliationEngine().reconcile_sources([p1], [s1], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 2

    def test_merges_case_and_whitespace_variants(self):
        p1 = _adaptive("Iteris Inc.", source_url=self.ALGOLIA_URL, exhibitor_id="ex-5", booth="310")
        s1 = _adaptive(
            "  ITERIS INC.  ",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            detail_url="https://www.itsamericaevents.com/exhibitor/iteris",
        )
        groups = ReconciliationEngine().reconcile_sources([p1], [s1], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 1
        assert str(groups[0].record.detail_url) == "https://www.itsamericaevents.com/exhibitor/iteris"

    def test_never_merges_distinct_companies(self):
        p1 = _adaptive("Iteris Inc.", source_url=self.ALGOLIA_URL, booth="310")
        s1 = _adaptive(
            "Kapsch TrafficCom",
            source_url=self.DOM_URL,
            tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            method="DOM_CARD",
            booth="311",
        )
        groups = ReconciliationEngine().reconcile_sources([p1], [s1], submitted_url=self.SUBMITTED_URL)
        assert len(groups) == 2

    def test_coordinator_phase4_produces_zero_duplicate_companies(self):
        coord = WorkflowCoordinator(self.SUBMITTED_URL, budget=ScrapeBudget())
        coord.api_records = [
            _adaptive("Kapsch TrafficCom", source_url=self.ALGOLIA_URL, booth="1421", website="https://kapsch.net"),
            _adaptive("Iteris Inc.", source_url=self.ALGOLIA_URL, booth="1505", website="https://iteris.com"),
        ]
        coord.browser_records = [
            _adaptive(
                "Kapsch TrafficCom",
                source_url=self.DOM_URL,
                tier=EvidenceTier.TIER_3_CONTAINER_DOM,
                method="DOM_CARD",
                detail_url="https://www.itsamericaevents.com/exhibitors/kapsch",
                booth="1421",
            ),
            _adaptive(
                "Iteris Inc.",
                source_url=self.DOM_URL,
                tier=EvidenceTier.TIER_3_CONTAINER_DOM,
                method="DOM_CARD",
                detail_url="https://www.itsamericaevents.com/exhibitors/iteris",
                booth="1505",
            ),
        ]
        result = ScrapeResult(source_url=self.SUBMITTED_URL, final_url=self.SUBMITTED_URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=None)
        names = [r.company_name for r in result.records]
        assert len(names) == 2
        assert len(set(names)) == 2


# ---------------------------------------------------------------------------
# Stage C: UI-Label Filtering
# ---------------------------------------------------------------------------

class TestStageCUiLabelFiltering:
    def test_rejects_standalone_featured_and_ui_badges(self):
        for label in ("Featured", "Featured Exhibitor", "Sponsored", "View All", "Learn More"):
            res = classify_exhibitor_candidate(
                name=label,
                source_url="https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html",
            )
            assert res.action == "REJECT", f"Expected REJECT for {label}, got {res.action}"

    def test_preserves_real_company_containing_featured(self):
        res = classify_exhibitor_candidate(
            name="Featured Robotics Inc.",
            source_url="https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html",
            booth="404",
            website="https://featuredrobotics.example.com",
        )
        assert res.action == "KEEP"

    def test_preserves_featured_name_if_affirmative_booth_evidence(self):
        res = classify_exhibitor_candidate(
            name="Featured",
            source_url="https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html",
            booth="404",
            website="https://featured.example.com",
        )
        assert res.action != "REJECT"


# ---------------------------------------------------------------------------
# Stage D & Stage E: API Observability & Completeness Reporting
# ---------------------------------------------------------------------------

class TestStageDObservabilityAndStageECompleteness:
    URL = "https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html#/"

    def test_api_record_count_and_unverified_completeness(self):
        coord = WorkflowCoordinator(self.URL, budget=ScrapeBudget())
        coord.api_records = [
            _adaptive("Kapsch TrafficCom", source_url="https://algolia.net/1/indexes/ex", booth="1421", website="https://kapsch.net"),
        ]
        result = ScrapeResult(source_url=self.URL, final_url=self.URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=None)

        assert coord.observability["api_record_count"] == 1
        assert coord.observability["final_api_record_count"] == 1
        assert coord.observability["reconciled_record_count"] == 1
        assert result.quality_status == "COMPLETE"
        assert coord.observability["completeness_verification"] == "UNVERIFIED"

    def test_verified_completeness_when_expected_total_met(self):
        coord = WorkflowCoordinator(self.URL, budget=ScrapeBudget())
        coord.api_records = [
            _adaptive("Kapsch TrafficCom", source_url="https://algolia.net/1/indexes/ex", booth="1421", website="https://kapsch.net"),
            _adaptive("Iteris Inc.", source_url="https://algolia.net/1/indexes/ex", booth="1505", website="https://iteris.com"),
        ]
        result = ScrapeResult(source_url=self.URL, final_url=self.URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=2)

        assert coord.observability["completeness_verification"] == "VERIFIED"

    def test_partial_completeness_when_budget_limited(self):
        coord = WorkflowCoordinator(self.URL, budget=ScrapeBudget())
        coord.budget_limited = True
        coord.api_records = [
            _adaptive("Kapsch TrafficCom", source_url="https://algolia.net/1/indexes/ex", booth="1421", website="https://kapsch.net"),
        ]
        result = ScrapeResult(source_url=self.URL, final_url=self.URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=10)

        assert coord.observability["completeness_verification"] == "PARTIAL"
