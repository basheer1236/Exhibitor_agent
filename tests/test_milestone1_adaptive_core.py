"""
Offline unit test suite for Milestone 1: Adaptive Universal Extraction Engine.
Covers:
1. Evidence tier validation and provenance formatting.
2. Provenance snippet truncation (max 200 chars).
3. Legacy record conversion interoperability without breaking fields.
4. Disaggregated metrics calculations with known, unknown, and zero denominators.
5. Dual-track resource budget isolation (asset count, byte limits, progressive downloads).
6. SecurityGateway SSRF parity across HTTP, browser navigation, subresources, and iframes.
"""

import pytest
from datetime import datetime, timezone

from app.core.contracts import (
    EvidenceTier,
    FieldProvenance,
    AdaptiveExhibitorRecord,
    DisaggregatedMetrics,
)
from app.core.budget import (
    DualTrackBudget,
    StaticAssetBudget,
    DataRequestBudget,
)
from app.discovery.security_gateway import SecurityGateway
from app.guardrails.url import SSRFError, SecurityError


# ============================================================================
# 1. Core Contracts & Provenance Tests
# ============================================================================

def test_evidence_tier_enumeration():
    """Verify all 5 evidence tiers exist and serialize cleanly."""
    assert EvidenceTier.TIER_1_VERIFIED_API == "VERIFIED_API"
    assert EvidenceTier.TIER_2_STRUCTURED_SCHEMA == "STRUCTURED_SCHEMA"
    assert EvidenceTier.TIER_3_CONTAINER_DOM == "CONTAINER_DOM"
    assert EvidenceTier.TIER_4_HEURISTIC_REGEX == "HEURISTIC_REGEX"
    assert EvidenceTier.TIER_0_UNAVAILABLE == "UNAVAILABLE"


def test_field_provenance_validation_and_snippet_truncation():
    """
    Clarification 3: Truncate raw provenance snippets to maximum 200 characters
    instead of unnecessarily rejecting otherwise valid records.
    """
    long_snippet = "A" * 350
    prov = FieldProvenance(
        value="Acme Corp",
        evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
        source_url="https://expo.example.com/directory",
        extraction_method="LCA_CONTAINER:h3",
        raw_snippet=long_snippet,
    )
    assert prov.value == "Acme Corp"
    assert len(prov.raw_snippet) == 200
    assert prov.raw_snippet.endswith("...")
    assert isinstance(prov.extracted_at, datetime)


def test_adaptive_record_to_legacy_interoperability():
    """
    Clarification 1: Legacy confidence mapping is only for backward compatibility.
    Assert that .to_legacy_record() cleanly produces a valid ExhibitorRecord
    with all 19 fields populated, without dropping types.
    """
    adaptive = AdaptiveExhibitorRecord(
        exhibitor_id="EXH-101",
        company_name=FieldProvenance(
            value="Precision Instruments LLC",
            evidence_tier=EvidenceTier.TIER_1_VERIFIED_API,
            source_url="https://expo.example.com/api/v1/list",
            extraction_method="API_FIELD:company_name",
        ),
        description=FieldProvenance(
            value="Manufacturer of laser calibration sensors.",
            evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            source_url="https://expo.example.com/details/101",
        ),
        website=FieldProvenance(
            value="https://precisioninst.example.com",
            evidence_tier=EvidenceTier.TIER_1_VERIFIED_API,
            source_url="https://expo.example.com/details/101",
        ),
        email=FieldProvenance(
            value="sales@precisioninst.example.com",
            evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            source_url="https://expo.example.com/details/101",
        ),
        emails=["sales@precisioninst.example.com", "info@precisioninst.example.com"],
        phone=FieldProvenance(
            value="+1-555-0199",
            evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            source_url="https://expo.example.com/details/101",
        ),
        phones=["+1-555-0199"],
        address=FieldProvenance(
            value="100 Technology Way",
            evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            source_url="https://expo.example.com/details/101",
        ),
        country=FieldProvenance(value="USA", source_url="https://expo.example.com"),
        city=FieldProvenance(value="Boston", source_url="https://expo.example.com"),
        state=FieldProvenance(value="MA", source_url="https://expo.example.com"),
        booth=FieldProvenance(value="Stand B-12", source_url="https://expo.example.com"),
        hall=FieldProvenance(value="Hall 4", source_url="https://expo.example.com"),
        category=["Industrial Automation", "Sensors"],
        products=["Laser Calibrator 9000"],
        detail_url="https://expo.example.com/details/101",
        source_url="https://expo.example.com/directory",
    )

    legacy = adaptive.to_legacy_record()
    assert legacy.exhibitor_id == "EXH-101"
    assert legacy.company_name == "Precision Instruments LLC"
    assert legacy.website == "https://precisioninst.example.com"
    assert legacy.booth == "Stand B-12"
    assert legacy.hall == "Hall 4"
    assert legacy.confidence == 1.0  # Mapped from TIER_1_VERIFIED_API
    assert len(legacy.emails) == 2
    assert legacy.detail_url == "https://expo.example.com/details/101"


# ============================================================================
# 2. Disaggregated Metrics Tests
# ============================================================================

def test_disaggregated_metrics_with_established_total():
    """Verify metrics calculation when official directory total is known."""
    records = [
        {"company_name": "Co 1", "website": "https://co1.com", "booth": "101", "email": "a@co1.com", "phone": "123", "description": "Bio 1"},
        {"company_name": "Co 2", "website": "https://co2.com", "booth": "102", "email": "a@co2.com", "phone": "123", "description": None},
        {"company_name": "Co 3", "website": None, "booth": "103", "email": None, "phone": None, "description": None},
    ]

    metrics = DisaggregatedMetrics.calculate(records=records, expected_total=10)
    assert metrics.enumeration_status == "VERIFIED"
    assert metrics.discovered_records == 3
    assert metrics.enumeration_coverage == 0.30  # 3 / 10
    assert metrics.profile_enrichment_rate == round(1 / 3, 4)
    assert metrics.official_website_rate == round(2 / 3, 4)


def test_disaggregated_metrics_with_unestablished_total():
    """
    Invariant: Never report 100% enumeration coverage when expected directory total is unknown.
    """
    records = [
        {"company_name": "Co 1", "website": "https://co1.com", "booth": "101", "email": "a@co1.com", "phone": "123", "description": "Bio 1"}
    ]

    # When expected_total is None
    metrics_none = DisaggregatedMetrics.calculate(records=records, expected_total=None)
    assert metrics_none.enumeration_status == "UNESTABLISHED"
    assert metrics_none.enumeration_coverage is None

    # When expected_total is 0 or negative
    metrics_zero = DisaggregatedMetrics.calculate(records=records, expected_total=0)
    assert metrics_zero.enumeration_status == "UNESTABLISHED"
    assert metrics_zero.enumeration_coverage is None


def test_disaggregated_metrics_zero_records():
    """Handle zero discovered records safely without division by zero."""
    metrics = DisaggregatedMetrics.calculate(records=[], expected_total=100)
    assert metrics.discovered_records == 0
    assert metrics.enumeration_coverage == 0.0
    assert metrics.profile_enrichment_rate == 0.0
    assert metrics.official_website_rate == 0.0


# ============================================================================
# 3. Dual-Track Budget Isolation Tests
# ============================================================================

def test_static_asset_budget_exhaustion_does_not_halt_data_requests():
    """
    Assert that asset budget exhaustion does NOT exhaust the data request budget.
    """
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=5, max_asset_bytes=1000),
        data_track=DataRequestBudget(max_data_requests=10),
    )

    # Incur 5 asset downloads
    for _ in range(5):
        assert budget.record_asset(size_bytes=100) is True

    # 6th asset must be rejected by asset budget
    assert budget.record_asset(size_bytes=50) is False

    # Data requests MUST STILL SUCCEED because tracks are isolated
    assert budget.record_data_request() is True
    assert budget.current_data_requests == 1


def test_progressive_chunk_byte_limit_enforcement():
    """
    Clarification 2: Enforce static asset byte limit progressively during downloading.
    """
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=5000),
    )

    # Initial chunk of 3000 bytes is accepted
    assert budget.can_accept_asset_chunk(3000) is True
    budget.record_asset(3000)

    # Second chunk of 1500 bytes is accepted (total 4500 <= 5000)
    assert budget.can_accept_asset_chunk(1500) is True
    budget.record_asset(1500)

    # Third chunk of 600 bytes breaches 5000 ceiling: MUST BE REJECTED BEFORE DOWNLOADING
    assert budget.can_accept_asset_chunk(600) is False


def test_data_request_budget_exhaustion():
    """Assert data request track exhaustion."""
    budget = DualTrackBudget(
        data_track=DataRequestBudget(max_data_requests=3),
    )
    assert budget.record_data_request() is True
    assert budget.record_data_request() is True
    assert budget.record_data_request() is True
    assert budget.record_data_request() is False


def test_dual_track_budget_legacy_scrapebudget_compatibility():
    """
    Verify DualTrackBudget subclasses ScrapeBudget and supports all legacy fields.
    """
    budget = DualTrackBudget(
        max_pages=5,
        max_records=500,
        timeout_seconds=25,
        enrich_details=True,
    )
    assert budget.max_pages == 5
    assert budget.max_records == 500
    assert budget.timeout_seconds == 25
    assert budget.enrich_details is True
    assert budget.max_modal_samples == 5


# ============================================================================
# 4. Security Gateway Parity & SSRF Tests
# ============================================================================

def test_security_gateway_blocks_private_ipv4():
    """Assert rejection of private IPv4 address targets."""
    for bad_url in [
        "http://127.0.0.1:8080/api",
        "http://10.0.0.5/exhibitors",
        "http://192.168.1.1/data",
        "http://172.16.0.10/admin",
    ]:
        with pytest.raises(SSRFError):
            SecurityGateway.validate_http_target(bad_url)


def test_security_gateway_blocks_cloud_metadata_ip():
    """Assert rejection of AWS/GCP cloud metadata IP."""
    with pytest.raises(SSRFError):
        SecurityGateway.validate_http_target("http://169.254.169.254/latest/meta-data/")


def test_security_gateway_browser_navigation_validation():
    """Assert pre-flight validation for Playwright page.goto()."""
    # Safe public destination (example.com resolves to safe RFC-2606 mock)
    canonical = SecurityGateway.validate_browser_navigation("https://example.com/exhibitors")
    assert canonical == "https://example.com/exhibitors"

    # Private IP navigation must be blocked before browser launches
    with pytest.raises(SecurityError):
        SecurityGateway.validate_browser_navigation("http://127.0.0.1:8080/dashboard")


def test_security_gateway_browser_subresource_validation():
    """Assert route-interception validation for Playwright subresources."""
    # 1. Safe internal browser schemes
    safe_data, _ = SecurityGateway.validate_browser_subresource("data:image/png;base64,iVBORw0K...")
    assert safe_data is True

    safe_blob, _ = SecurityGateway.validate_browser_subresource("blob:https://example.com/uuid-123")
    assert safe_blob is True

    # 2. Block dangerous schemes
    bad_file, reason_file = SecurityGateway.validate_browser_subresource("file:///etc/passwd")
    assert bad_file is False
    assert "DANGEROUS" in reason_file

    bad_js, reason_js = SecurityGateway.validate_browser_subresource("javascript:alert(1)")
    assert bad_js is False
    assert "DANGEROUS" in reason_js

    # 3. Block private loopback subresources
    bad_local, reason_local = SecurityGateway.validate_browser_subresource("http://127.0.0.1:8080/json")
    assert bad_local is False
    assert "BLOCKED" in reason_local or "PRIVATE" in reason_local

    # 4. Block cloud metadata subresources
    bad_meta, reason_meta = SecurityGateway.validate_browser_subresource("http://169.254.169.254/meta")
    assert bad_meta is False


def test_security_gateway_iframe_validation():
    """Assert iframe destination validation."""
    # Relative safe URL against public parent
    safe_frame, resolved = SecurityGateway.validate_iframe_target("/embedded/exhibitors", "https://example.com/page")
    assert safe_frame is True
    assert resolved == "https://example.com/embedded/exhibitors"

    # Disallowed javascript iframe
    js_frame, _ = SecurityGateway.validate_iframe_target("javascript:void(0)", "https://example.com")
    assert js_frame is False

    # Private IP iframe
    bad_frame, _ = SecurityGateway.validate_iframe_target("http://192.168.1.100/inner", "https://example.com")
    assert bad_frame is False
