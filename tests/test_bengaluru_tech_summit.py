"""
tests/test_bengaluru_tech_summit.py
Regression test for Bengaluru Tech Summit 2026 exhibitor extraction.
Verifies that:
1. Language switchers and event navigation links (Payment Details, Awards, Sponsorship, etc.) are rejected as stopwords.
2. Iframe embedded data URL (embed_data=1) is discovered as an API candidate.
3. CollectionVerifier accepts minified JSON keys (c, n, w, s, h).
4. APIRecordMapper extracts company name, website, hall, and booth correctly.
5. ReconciliationEngine prevents loose website navigation links from polluting verified API datasets.
"""

import json
from pathlib import Path
import pytest

from app.core.contracts import AdaptiveExhibitorRecord, EvidenceTier, FieldProvenance
from app.discovery.api import find_api_candidates, evaluate_api_payload, rank_api_candidates
from app.discovery.api_verifier import CollectionVerifier
from app.extraction.api_mapper import APIRecordMapper
from app.extraction.api_records import extract_api_records
from app.extraction.html_records import _is_valid_company_name, extract_html_records
from app.extraction.reconciliation import ReconciliationEngine

FIXTURE_DIR = Path("C:/universal_exhibitor_agent_scrapling")


def test_language_and_nav_stopwords_rejected():
    """Verify that language names and event navigation titles are not classified as company names."""
    invalid_titles = [
        "English", "French", "Spanish", "German", "Japanese", "Russian", "Hindi", "Mandarin",
        "Payment Details", "Detailed Agenda", "Photo & Video Gallery", "Programme At-a-glance",
        "Social Media Kit", "Speakers", "Awards", "Sponsorship", "Enquiry", "Attend",
        "Organisers", "Venue Map", "Pavilions", "Conference Stages", "Green BTS",
    ]
    for title in invalid_titles:
        assert not _is_valid_company_name(title), f"'{title}' should NOT be recognized as a valid company name"


def test_bengaluru_html_rejects_dropdown_items():
    """Verify that the parent page HTML returns 0 junk exhibitor records."""
    html_path = FIXTURE_DIR / "bengaluru.html"
    if html_path.exists():
        html = html_path.read_text(encoding="utf-8")
        records = extract_html_records(html, "https://www.bengalurutechsummit.com/exhibitor-list.php")
        assert len(records) == 0, f"Expected 0 records from parent page, got {len(records)}"


def test_iframe_api_candidate_discovery():
    """Verify that find_api_candidates finds the dataUrl in the iframe script."""
    iframe_path = FIXTURE_DIR / "bengaluru_iframe.html"
    if iframe_path.exists():
        html = iframe_path.read_text(encoding="utf-8")
        apis = find_api_candidates(html, "https://www.bengalurutechsummit.com/exhibitor-list.php?embed_frame=1")
        expected_endpoint = "https://www.bengalurutechsummit.com/exhibitor-list.php?embed_data=1"
        assert expected_endpoint in apis, f"Expected {expected_endpoint} in candidates {apis}"


def test_bengaluru_json_verification_and_extraction():
    """Verify that CollectionVerifier and APIRecordMapper cleanly process bengaluru_data.json."""
    json_path = FIXTURE_DIR / "bengaluru_data.json"
    if json_path.exists():
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        items = payload.get("data", [])
        assert len(items) == 1377

        # 1. CollectionVerifier verification
        cv = CollectionVerifier()
        is_valid = cv._is_valid_exhibitor_collection(items)
        assert is_valid, "Collection should be verified as valid exhibitor entities"

        # 2. evaluate_api_payload
        endpoint = "https://www.bengalurutechsummit.com/exhibitor-list.php?embed_data=1"
        eval_res = evaluate_api_payload(payload, endpoint)
        assert eval_res["valid_exhibitor_api"] is True
        assert eval_res["useful_records"] >= 1350

        # 3. extract_api_records
        records = extract_api_records(payload, endpoint)
        assert len(records) == 1377

        first = records[0]
        assert "Opt IT Technologies" in first.company_name
        assert first.website == "https://www.optit.ai"
        assert first.hall == "Hall 1A"
        assert first.booth == "H1A068"

        # 4. APIRecordMapper
        mapper = APIRecordMapper(endpoint)
        mapped = mapper.map_record(items[0])
        assert mapped is not None
        assert "Opt IT Technologies" in mapped.company_name.value
        assert mapped.website.value == "https://www.optit.ai"
        assert mapped.hall.value == "Hall 1A"
        assert mapped.booth.value == "H1A068"


def test_reconciliation_rejects_unmatched_secondary_nav_links():
    """Verify that ReconciliationEngine does not append loose secondary links to a verified API dataset."""
    engine = ReconciliationEngine()

    # 25 primary verified API records
    primary = [
        AdaptiveExhibitorRecord(
            company_name=FieldProvenance(
                value=f"Real Exhibitor {i}",
                evidence_tier=EvidenceTier.TIER_1_VERIFIED_API,
                source_url="https://example.com/api",
            ),
            booth=FieldProvenance(value=f"B-{i}", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api"),
            source_url="https://example.com/api",
        )
        for i in range(25)
    ]

    # Secondary loose link without booth/hall
    secondary_junk = [
        AdaptiveExhibitorRecord(
            company_name=FieldProvenance(
                value="Payment Details",
                evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
                source_url="https://example.com",
            ),
            source_url="https://example.com",
        ),
        AdaptiveExhibitorRecord(
            company_name=FieldProvenance(
                value="Conference Stages",
                evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
                source_url="https://example.com",
            ),
            source_url="https://example.com",
        ),
    ]

    reconciled = engine.reconcile_sources(primary, secondary_junk)
    # The 2 junk links should be completely omitted from the final 25 records
    assert len(reconciled) == 25, f"Expected 25 records, got {len(reconciled)}"
    names = [r.record.company_name.value for r in reconciled]
    assert "Payment Details" not in names
    assert "Conference Stages" not in names
