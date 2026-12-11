"""Regression tests for the 4 confirmed defects from the Large Directory Extraction Quality Investigation."""
from __future__ import annotations

from pathlib import Path

from app.agents.workflow_coordinator import WorkflowCoordinator
from app.core.contracts import AdaptiveExhibitorRecord, EvidenceTier, FieldProvenance
from app.extraction.normalizer import is_domain_or_url, normalize_website
from app.models.scrape_budget import ScrapeBudget
from app.quality.classifier import classify_exhibitor_candidate


SOURCE_URL = "https://example-expo.com/exhibitors"


def _prov(val, tier=EvidenceTier.TIER_3_CONTAINER_DOM, method="DOM_TABLE_ROW"):
    return FieldProvenance(value=val, evidence_tier=tier, extraction_method=method, source_url=SOURCE_URL)


class TestClassifierSponsorAndSpeakerBoundaryFixes:
    def test_preserves_five_false_rejected_exhibitors_without_booth(self):
        companies = [
            "ACT Dust Collectors",
            "Changzhou Wujin Golden Globe Welding and Cutting Machinery Co Ltd",
            "Diamond Ground Products Inc",
            "Diamond H2O",
            "Diamond Saw Works, Inc",
        ]
        for name in companies:
            res = classify_exhibitor_candidate(
                name=name,
                source_url=SOURCE_URL,
                container_tag="tr",
                detail_url=f"{SOURCE_URL}/detail/1",
                container_classes=["exhibitor-row"],
            )
            assert res.action == "KEEP", f"Expected KEEP for {name}, got {res.action} ({res.reasons})"

    def test_still_rejects_true_sponsors_and_speakers_without_booth(self):
        sponsor_carousel = classify_exhibitor_candidate(
            name="Acme Corp",
            source_url=SOURCE_URL,
            container_classes=["sponsors-carousel"],
        )
        assert sponsor_carousel.action == "REJECT"

        tier_label = classify_exhibitor_candidate(
            name="Diamond",
            source_url=SOURCE_URL,
        )
        assert tier_label.action == "REJECT"

        speaker = classify_exhibitor_candidate(
            name="Dr. Jane Smith",
            source_url=SOURCE_URL,
            container_classes=["speakers-list"],
        )
        assert speaker.action == "REJECT"

    def test_preserves_exhibiting_sponsor_with_booth(self):
        res = classify_exhibitor_candidate(
            name="Diamond Sponsor Corp",
            source_url=SOURCE_URL,
            booth="B-101",
            container_classes=["sponsors-carousel"],
        )
        assert res.action == "KEEP"


class TestContextAwareWebsiteNormalization:
    def test_rejects_bare_script_filenames_and_placeholder_hosts(self):
        assert is_domain_or_url("sendpage.aspx") is False
        assert normalize_website("sendpage.aspx") is None
        assert normalize_website("contact.php") is None
        assert normalize_website("http://www.entersite.com/") is None
        assert normalize_website("https://entersite.com") is None

    def test_preserves_legitimate_exhibitor_urls_with_aspx_or_html_paths(self):
        assert normalize_website("https://www.acmecorp.com/contact.aspx") == "https://www.acmecorp.com/contact.aspx"
        assert normalize_website("https://www.acmecorp.com/about.html") == "https://www.acmecorp.com/about.html"


class TestPhase4VerifiedCountAndFrontendRendering:
    def test_phase4_accounting_populated(self):
        from app.core.contracts import CandidateProvenance
        from app.models.scrape_result import ScrapeResult

        coord = WorkflowCoordinator(SOURCE_URL, budget=ScrapeBudget())
        coord.static_records = [
            AdaptiveExhibitorRecord(
                company_name=_prov("Diamond Saw Works, Inc"),
                booth=_prov("101"),
                website=_prov("https://diamondsaw.example.com"),
                source_url=SOURCE_URL,
            ),
            AdaptiveExhibitorRecord(
                company_name=_prov("ACT Dust Collectors"),
                detail_url=f"{SOURCE_URL}/act",
                source_url=SOURCE_URL,
                provenance_context=CandidateProvenance(
                    source_url=SOURCE_URL,
                    extraction_method="DOM_TABLE_ROW",
                    container_tag="tr",
                    container_classes=["exhibitor-row"],
                ),
            ),
        ]
        result = ScrapeResult(source_url=SOURCE_URL, final_url=SOURCE_URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=None)
        acct = coord.observability.get("phase4_accounting", {})
        assert acct["final_keep_count"] == len(result.records) == 2
        assert acct["verified_exhibitors"] >= 1
        assert acct["verified_exhibitors"] + acct["likely_exhibitors"] == len(result.records)

    def test_server_ui_extracts_classification_string_not_object(self):
        server_src = Path(r"C:\universal_exhibitor_agent\app\ui\server.py").read_text(encoding="utf-8")
        assert "clsObj.classification || clsObj.entity_type" in server_src
        assert "rawRec.source_url" in server_src
