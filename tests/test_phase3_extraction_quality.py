"""
Phase 3 Regression Tests — Extraction Quality & False-Positive Reduction.
"""

from datetime import datetime, timezone
from unittest.mock import patch

from app.agents.workflow_coordinator import WorkflowCoordinator, legacy_to_adaptive
from app.core.contracts import (
    CandidateProvenance,
    EvidenceTier,
)
from app.extraction.html_records import extract_html_records
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.quality.classifier import classify_exhibitor_candidate
from app.quality.evaluator import evaluate_extraction_quality


def test_verified_api_genuine_company_without_booth_or_website_is_keep():
    """1. Verified API record without booth/website scores >= 0.45 (LIKELY_EXHIBITOR / KEEP)."""
    res = classify_exhibitor_candidate(
        name="Apex Robotics",
        source_url="https://api.example.com/exhibitors",
        is_verified_api=True,
    )
    assert res.action == "KEEP"
    assert res.classification.value == "LIKELY_EXHIBITOR"
    assert res.confidence >= 0.45
    assert "Corroborated by verified exhibitor API collection" in res.reasons


def test_verified_api_sponsor_and_nav_are_still_rejected():
    """2. Verified API provenance does not auto-KEEP sponsors or navigation labels."""
    sponsor_res = classify_exhibitor_candidate(
        name="Platinum Sponsor Inc",
        source_url="https://api.example.com/exhibitors",
        surrounding_text="Official Platinum Sponsor",
        is_verified_api=True,
    )
    assert sponsor_res.action == "REJECT"
    assert sponsor_res.event_role.value == "SPONSOR"

    nav_res = classify_exhibitor_candidate(
        name="Privacy Policy",
        source_url="https://api.example.com/exhibitors",
        is_verified_api=True,
    )
    assert nav_res.action == "REJECT"


def test_classifier_default_is_verified_api_false_and_thresholds_preserved():
    """3. Default is_verified_api=False preserves prior scoring and 0.70/0.45 thresholds."""
    bare = classify_exhibitor_candidate(
        name="Apex Robotics",
        source_url="https://example.com/exhibitors",
    )
    assert bare.action == "REVIEW"
    assert bare.confidence < 0.45

    verified = classify_exhibitor_candidate(
        name="Apex Robotics GmbH",
        source_url="https://example.com/exhibitors",
        booth="A-101",
        website="https://apex-robotics.de",
    )
    assert verified.action == "KEEP"
    assert verified.classification.value == "VERIFIED_EXHIBITOR"
    assert verified.confidence >= 0.70


def test_review_candidate_quarantined_out_of_confirmed_records():
    """4. REVIEW candidates are quarantined in observability['review_records'] and excluded from result.records."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_CARD",
        container_tag="div",
        container_classes=["item"],
    )
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Ambiguous Name Only", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=prov,
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 0
    assert len(coord.observability["review_records"]) == 1
    rev = coord.observability["review_records"][0]
    assert rev["company_name"] == "Ambiguous Name Only"
    assert rev["status"] == "PENDING_REVIEW"


def test_review_candidate_promoted_to_keep_after_reconciliation_booth():
    """5. A REVIEW candidate that gains a booth via reconciliation is re-evaluated as KEEP."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    prov_weak = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_CARD",
    )
    prov_strong = CandidateProvenance(
        source_url="https://api.example.com/exhibitors",
        extraction_method="API_JSON",
        is_verified_api=True,
    )
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Delta Photonics", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=prov_weak,
        ),
    ]
    coord.api_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Delta Photonics",
                booth="B-204",
                source_url="https://api.example.com/exhibitors",
            ),
            "https://api.example.com/exhibitors",
            EvidenceTier.TIER_1_VERIFIED_API,
            provenance_context=prov_strong,
        ),
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 1
    assert res.records[0].company_name == "Delta Photonics"
    assert res.records[0].booth == "B-204"
    assert len(coord.observability["review_records"]) == 0


def test_review_candidate_promoted_to_keep_after_detail_enrichment():
    """6. A REVIEW candidate that gains a booth during detail enrichment is promoted to KEEP."""
    coord = WorkflowCoordinator(
        url="https://example.com/exhibitors",
        budget=ScrapeBudget(max_records=20, enrich_details=True),
    )
    prov = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_DETAIL",
    )
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(
                company_name="Nova Sensors",
                detail_url="https://example.com/exhibitor/nova",
                source_url="https://example.com/exhibitors",
            ),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=prov,
        )
    ]

    def fake_enrich(records, budget=None, current_requests=0, **kwargs):
        for r in records:
            r.booth = "H3-12"
        return records, 1

    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    with patch("app.agents.workflow_coordinator.enrich_records", side_effect=fake_enrich):
        coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 1
    assert res.records[0].company_name == "Nova Sensors"
    assert res.records[0].booth == "H3-12"
    assert len(coord.observability["review_records"]) == 0


def test_review_candidate_still_review_after_enrichment_is_deduplicated_in_quarantine():
    """7. Duplicate REVIEW candidates remaining REVIEW after enrichment are deduplicated in review_records."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    p1 = CandidateProvenance(source_url="https://example.com/p1", extraction_method="HTML_CARD")
    p2 = CandidateProvenance(source_url="https://example.com/p2", extraction_method="HTML_CARD")
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Uncertain Labs", source_url="https://example.com/p1"),
            "https://example.com/p1",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=p1,
        ),
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Uncertain Labs", source_url="https://example.com/p2"),
            "https://example.com/p2",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=p2,
        ),
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    with patch("app.agents.workflow_coordinator.enrich_records", side_effect=lambda recs, **kw: (recs, 0)):
        coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 0
    assert len(coord.observability["review_records"]) == 1
    assert coord.observability["review_records"][0]["status"] == "PENDING_REVIEW"


def test_reject_candidates_routed_to_rejected_records_only():
    """8. REJECT candidates (sponsors, nav) enter rejected_records, never records or review_records."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    prov_sponsor = CandidateProvenance(
        source_url="https://example.com/exhibitors",
        extraction_method="HTML_CARD",
        ancestor_classes=["sponsors-section"],
        surrounding_text="Gold Sponsor",
    )
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Mega Sponsor Ltd", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=prov_sponsor,
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 0
    assert len(coord.observability["review_records"]) == 0
    assert len(res.rejected_records) == 1
    assert res.rejected_records[0]["company_name"] == "Mega Sponsor Ltd"


def test_container_ranking_prefers_exhibitor_booths_over_raw_count():
    """9. Generic repeated-container ranking prefers booth-bearing exhibitor cards over larger generic item lists."""
    nav_items = "\n".join(
        f'<div class="item"><h3>Menu Topic {i}</h3><a href="/topic/{i}">Explore</a></div>'
        for i in range(1, 13)
    )
    exhibitor_cards = "\n".join(
        f'<div class="exhibitor-card"><h3>Exhibitor Co {i}</h3><span>Booth A-{i}0</span><a href="/exhibitor/{i}">View</a></div>'
        for i in range(1, 5)
    )
    html = f"<html><body><div class='nav-grid'>{nav_items}</div><div class='dir-grid'>{exhibitor_cards}</div></body></html>"
    records = extract_html_records(html, "https://example.com/exhibitors")
    names = [r.company_name for r in records]
    assert len(records) == 4
    assert all(n.startswith("Exhibitor Co") for n in names)


def test_container_ranking_still_supports_no_booth_exhibitor_directory():
    """10. Container ranking does not require booths; genuine no-booth directories still extract."""
    cards = "\n".join(
        f'<div class="exhibitor-item"><h3>BioMed {i}</h3><a href="https://biomed{i}.com">Website</a></div>'
        for i in range(1, 5)
    )
    html = f"<html><body><section>{cards}</section></body></html>"
    records = extract_html_records(html, "https://example.com/exhibitors")
    assert len(records) == 4
    assert all(r.company_name.startswith("BioMed") for r in records)


def test_quality_evaluator_populates_identity_metrics_without_changing_quality_score():
    """11. Identity confidence metrics are populated while quality_score formula is unchanged."""
    records = [
        ExhibitorRecord(
            company_name="Alpha Corp",
            detail_url="https://example.com/exhibitor/alpha",
            source_url="https://example.com/exhibitors",
        ),
        ExhibitorRecord(
            company_name="Beta GmbH",
            detail_url="https://example.com/exhibitor/beta",
            source_url="https://example.com/exhibitors",
        ),
    ]
    baseline = evaluate_extraction_quality(records=records, pages_scraped=1)
    with_audit = evaluate_extraction_quality(
        records=records,
        pages_scraped=1,
        classification_audit=[
            {"action": "KEEP", "entity_type": "VERIFIED_EXHIBITOR", "confidence": 0.85},
            {"action": "KEEP", "entity_type": "LIKELY_EXHIBITOR", "confidence": 0.55},
            {"action": "REVIEW", "entity_type": "REVIEW", "confidence": 0.30},
        ],
        review_count=1,
        page_verification_confidence=0.92,
    )
    assert with_audit.quality_score == baseline.quality_score
    assert with_audit.verified_exhibitor_count == 1
    assert with_audit.likely_exhibitor_count == 1
    assert with_audit.review_count == 1
    assert with_audit.identity_confidence_score == 0.7
    assert with_audit.page_verification_confidence == 0.92


def test_quality_evaluator_does_not_penalize_missing_optional_booth_or_website():
    """12. Missing optional booth/website does not cause FAILED status when detail_url is present."""
    records = [
        ExhibitorRecord(
            company_name="Gamma Robotics",
            detail_url="https://example.com/exhibitor/gamma",
            source_url="https://example.com/exhibitors",
        )
    ]
    q = evaluate_extraction_quality(records=records, pages_scraped=1)
    assert q.quality_status.value == "COMPLETE"
    assert q.quality_score == 1.0


def test_exhibitor_record_19_field_contract_preserved():
    """13. ExhibitorRecord maintains exact 19-field contract."""
    assert len(ExhibitorRecord.model_fields) == 19


def test_phase4_end_to_end_partition_and_quality_wiring():
    """14. _run_phase_4 partitions KEEP, REVIEW, REJECT and wires identity quality metrics."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    coord.api_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Confirmed API Co", booth="A-1", source_url="https://example.com/api"),
            "https://example.com/api",
            EvidenceTier.TIER_1_VERIFIED_API,
        )
    ]
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Uncertain Static Co", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=CandidateProvenance(source_url="https://example.com/exhibitors", extraction_method="HTML_CARD"),
        ),
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Gold Sponsor", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=CandidateProvenance(
                source_url="https://example.com/exhibitors",
                extraction_method="HTML_CARD",
                surrounding_text="Official Gold Sponsor",
            ),
        ),
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=3)

    assert [r.company_name for r in res.records] == ["Confirmed API Co"]
    assert len(coord.observability["review_records"]) == 1
    assert coord.observability["review_records"][0]["company_name"] == "Uncertain Static Co"
    assert len(res.rejected_records) == 1
    assert res.rejected_records[0]["company_name"] == "Gold Sponsor"
    assert res.quality is not None
    assert res.quality.verified_exhibitor_count == 1
    assert res.quality.review_count == 1


def test_provenance_authority_api_then_html_preserves_verified_api():
    """15. API provenance followed by HTML provenance preserves is_verified_api=True."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    coord.api_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Omega Optics", source_url="https://api.example.com/list"),
            "https://api.example.com/list",
            EvidenceTier.TIER_1_VERIFIED_API,
            provenance_context=CandidateProvenance(
                source_url="https://api.example.com/list",
                extraction_method="TIER_1_VERIFIED_API",
                is_verified_api=True,
            ),
        )
    ]
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Omega Optics", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=CandidateProvenance(
                source_url="https://example.com/exhibitors",
                extraction_method="HTML_LINK",
                is_verified_api=False,
            ),
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 1
    assert res.records[0].company_name == "Omega Optics"
    assert len(coord.observability["review_records"]) == 0


def test_provenance_authority_html_then_api_preserves_verified_api():
    """16. HTML provenance followed by API provenance still selects verified API provenance."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    api_adap = legacy_to_adaptive(
        ExhibitorRecord(company_name="Sigma Laser", source_url="https://api.example.com/list"),
        "https://api.example.com/list",
        EvidenceTier.TIER_1_VERIFIED_API,
        provenance_context=CandidateProvenance(
            source_url="https://api.example.com/list",
            extraction_method="TIER_1_VERIFIED_API",
            is_verified_api=True,
        ),
    )
    html_adap = legacy_to_adaptive(
        ExhibitorRecord(company_name="Sigma Laser", source_url="https://example.com/exhibitors"),
        "https://example.com/exhibitors",
        EvidenceTier.TIER_3_CONTAINER_DOM,
        provenance_context=CandidateProvenance(
            source_url="https://example.com/exhibitors",
            extraction_method="HTML_LINK",
            is_verified_api=False,
        ),
    )
    # Simulate reconciliation returning HTML group before API group
    from app.extraction.reconciliation import ReconciledRecord
    with patch(
        "app.extraction.reconciliation.ReconciliationEngine.reconcile_sources",
        return_value=[ReconciledRecord(record=html_adap), ReconciledRecord(record=api_adap)],
    ):
        res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
        coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 1
    assert res.records[0].company_name == "Sigma Laser"


def test_unverified_api_does_not_receive_verified_status():
    """17. Unverified API provenance (is_verified_api=False) does not receive verified API boost."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    coord.api_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Unverified Co", source_url="https://api.example.com/raw"),
            "https://api.example.com/raw",
            EvidenceTier.TIER_2_STRUCTURED_SCHEMA,
            provenance_context=CandidateProvenance(
                source_url="https://api.example.com/raw",
                extraction_method="UNVERIFIED_API",
                is_verified_api=False,
            ),
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    coord._run_phase_4(res, profile=None, expected_total=1)

    assert len(res.records) == 0
    assert len(coord.observability["review_records"]) == 1
    assert coord.observability["review_records"][0]["classification"]["confidence"] < 0.45


def test_unrelated_same_name_candidates_do_not_inherit_verified_api_status():
    """18. Unrelated same-name candidates with different booths do not inherit another's is_verified_api."""
    coord = WorkflowCoordinator(url="https://example.com/exhibitors", budget=ScrapeBudget(max_records=20))
    coord.api_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Acme Global", booth="B-20", source_url="https://api.example.com/list"),
            "https://api.example.com/list",
            EvidenceTier.TIER_1_VERIFIED_API,
            provenance_context=CandidateProvenance(
                source_url="https://api.example.com/list",
                extraction_method="TIER_1_VERIFIED_API",
                is_verified_api=True,
            ),
        )
    ]
    coord.static_records = [
        legacy_to_adaptive(
            ExhibitorRecord(company_name="Acme Global", booth="A-10", source_url="https://example.com/exhibitors"),
            "https://example.com/exhibitors",
            EvidenceTier.TIER_3_CONTAINER_DOM,
            provenance_context=CandidateProvenance(
                source_url="https://example.com/exhibitors",
                extraction_method="HTML_CARD",
                is_verified_api=False,
            ),
        )
    ]
    res = ScrapeResult(source_url="https://example.com/exhibitors", started_at=datetime.now(timezone.utc))
    with patch("app.agents.workflow_coordinator.deduplicate_with_stats", side_effect=lambda recs: (recs, 0)):
        coord._run_phase_4(res, profile=None, expected_total=2)

    assert {r.booth for r in res.records} == {"B-20", "A-10"}
    audit_entries = coord.observability["classification_audit"]
    assert len(audit_entries) == 2
    api_audits = [a for a in audit_entries if "Corroborated by verified exhibitor API collection" in a["reasons"]]
    dom_audits = [a for a in audit_entries if "Corroborated by verified exhibitor API collection" not in a["reasons"]]
    assert len(api_audits) == 1
    assert len(dom_audits) == 1
