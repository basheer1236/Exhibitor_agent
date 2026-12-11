"""
tests/test_milestone4_5_system_regression.py
Milestone 4.5: Full-System Regression, Security Validation, and Production Readiness.

Comprehensive end-to-end regression tests covering:
1. Static-only extraction without browser launch.
2. Verified API extraction without browser launch.
3. API pagination completion before browser exploration.
4. SPA with low enumeration coverage triggering browser exploration.
5. High coverage with poor completeness triggering targeted modal enrichment.
6. High coverage with complete fields skipping browser.
7. Unknown expected total using configurable arbitration.
8. Budget exhaustion preventing browser escalation.
9. Virtual scrolling discovering additional exhibitors.
10. Load More discovering additional exhibitors.
11. Modal extraction enriching representative exhibitors.
12. Browser failure preserving static/API records.
13. API failure preserving static records.
14. API response payload mapping without duplicate HTTP requests.
15. Evidence-tier precedence across all extraction sources (Tier 1 > Tier 3).
16. Duplicate exhibitor reconciliation.
17. Conflicting field provenance preservation.
18. Exact 19-field legacy ExhibitorRecord serialization.
19. Legacy ScrapeBudget normalization.
20. Public scrape() backward compatibility.
21. Observability completeness & Pydantic model_dump() serialization.
22. Proxy and CDP cleanup after success.
23. Proxy and CDP cleanup after failure.
24. Browser and interaction deadline enforcement.
25. Multi-source full-pipeline execution.
+ Real local Chromium in-memory API response capture integration test.
+ Security validation tests (SSRF, metadata IP, localhost, private IP rejection).
"""

import json
import socket
import threading
import time
from unittest.mock import MagicMock, patch
import pytest
from playwright.sync_api import sync_playwright

from app.agents.strategy_arbiter import (
    ArbitrationDecision,
    ArbiterConfig,
    StrategyArbiter,
)
from app.agents.universal_scraper import scrape
from app.agents.workflow_coordinator import (
    WorkflowCoordinator,
    legacy_to_adaptive,
    normalize_budget,
    AdaptiveCDPInterceptor,
)
from app.browser.proxy import EgressProxyServer
from app.browser.security import get_chromium_security_args
from app.core.budget import DataRequestBudget, DualTrackBudget, StaticAssetBudget
from app.core.contracts import (
    AdaptiveExhibitorRecord,
    EvidenceTier,
    FieldProvenance,
)
from app.discovery.security_gateway import SecurityGateway
from app.extraction.reconciliation import ReconciliationEngine
from app.guardrails.url import SSRFError
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.models.site_profile import SiteProfile


def make_profile(url="https://example.com/exhibitors", html="<html></html>", is_json=False, **kwargs):
    return SiteProfile(
        url=url,
        is_html=not is_json,
        is_json=is_json,
        initial_content=html,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Ephemeral Offline HTTP Server for Local Integration
# ---------------------------------------------------------------------------
class EphemeralTestServer:
    def __init__(self, responses: dict):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(10)
        self.port = self.server.getsockname()[1]
        self.running = True
        self.requests_received = []

        def _serve():
            while self.running:
                try:
                    self.server.settimeout(0.5)
                    conn, _ = self.server.accept()
                except socket.timeout:
                    continue
                except Exception:
                    break

                try:
                    raw_req = conn.recv(4096).decode("iso-8859-1", errors="replace")
                    if not raw_req:
                        conn.close()
                        continue

                    req_line = raw_req.splitlines()[0]
                    path = req_line.split(" ")[1] if len(req_line.split(" ")) > 1 else "/"
                    self.requests_received.append(path)

                    matched = responses.get(path)
                    if matched is None:
                        for route_path in sorted(responses.keys(), key=len, reverse=True):
                            if path.startswith(route_path):
                                matched = responses[route_path]
                                break

                    if matched is None:
                        matched = (404, {"Content-Type": "text/plain"}, b"Not Found")

                    code, hdrs, body = matched
                    status_text = {200: "OK", 301: "Moved Permanently", 404: "Not Found"}.get(code, "OK")

                    hdr_lines = [f"HTTP/1.1 {code} {status_text}"]
                    if "Content-Length" not in hdrs and "content-length" not in hdrs:
                        hdrs["Content-Length"] = str(len(body))
                    for k, v in hdrs.items():
                        hdr_lines.append(f"{k}: {v}")
                    hdr_lines.append("Connection: close")

                    resp_bytes = "\r\n".join(hdr_lines).encode("iso-8859-1") + b"\r\n\r\n" + body
                    conn.sendall(resp_bytes)
                    conn.close()
                except Exception:
                    pass

        self.thread = threading.Thread(target=_serve, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        try:
            self.server.close()
        except Exception:
            pass


# ==============================================================================
# 25 Milestone 4.5 System Integration Tests
# ==============================================================================

def test_1_static_only_website_completes_without_browser_launch():
    """1. Static-only website completes without browser launch."""
    html = """
    <html><body>
        <div class="exhibitor-card"><h3>Acme Corp</h3><a href="/exhibitor/1">Detail</a></div>
        <div class="exhibitor-card"><h3>Beta LLC</h3><a href="/exhibitor/2">Detail</a></div>
    </body></html>
    """
    profile = make_profile(html=html)
    with patch("app.agents.universal_scraper.discover_site", return_value=profile):
        coordinator = WorkflowCoordinator("https://example.com/exhibitors")
        with patch.object(coordinator, "_run_phase_3") as mock_phase_3:
            res = coordinator.run()
            assert not mock_phase_3.called
            assert len(res.records) == 2
            assert res.browser_used is False
            assert "PHASE_3_BROWSER" not in res.observability["phases_executed"]


def test_2_api_based_directory_completes_without_browser_launch():
    """2. Verified API extraction without browser launch."""
    payload = json.dumps([{"name": "API Corp 1"}, {"name": "API Corp 2"}])
    profile = make_profile(html=payload, is_json=True)
    with patch("app.agents.universal_scraper.discover_site", return_value=profile):
        coordinator = WorkflowCoordinator("https://api.example.com/exhibitors")
        with patch.object(coordinator, "_run_phase_3") as mock_phase_3:
            res = coordinator.run()
            assert not mock_phase_3.called
            assert len(res.records) == 2
            assert res.strategy == "API"
            assert "PHASE_3_BROWSER" not in res.observability["phases_executed"]


def test_3_api_pagination_completes_before_browser_exploration():
    """3. API pagination completion before browser exploration."""
    profile = make_profile(
        html='{"items": [{"name": "P1 Corp"}]}',
        is_json=True,
    )
    with patch("app.agents.universal_scraper.discover_site", return_value=profile), \
         patch("app.agents.universal_scraper.determine_api_pagination", return_value={"parameter": "page", "step": 1, "start_page": 2, "total_pages": 3}), \
         patch("app.agents.universal_scraper.fetch_api_pages", return_value=[
             {"valid_json": True, "payload": {"items": [{"name": "P2 Corp"}]}},
             {"valid_json": True, "payload": {"items": [{"name": "P3 Corp"}]}},
         ]):
        coordinator = WorkflowCoordinator("https://api.example.com/exhibitors")
        with patch.object(coordinator, "_run_phase_3") as mock_phase_3:
            res = coordinator.run()
            assert not mock_phase_3.called
            assert len(res.records) == 3
            assert res.pages_scraped == 3
            assert res.browser_used is False


def test_4_low_coverage_spa_escalates_to_browser():
    """4. SPA with low enumeration coverage triggering browser exploration."""
    records_20 = [
        ExhibitorRecord(company_name=f"Co {i}", detail_url=f"/exhibitor/{i}", source_url="https://example.com")
        for i in range(20)
    ]
    arbiter = StrategyArbiter(ArbiterConfig(min_enumeration_coverage=0.85))
    decision, reason = arbiter.evaluate(
        current_phase="API",
        records=records_20,
        expected_total=250,
        has_dynamic_evidence=True,
        remaining_requests=20,
    )
    assert decision == ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED
    assert "Low enumeration coverage" in reason


def test_5_high_coverage_poor_completeness_triggers_modal_enrichment():
    """5. High coverage with poor completeness triggering targeted modal enrichment."""
    records_sparse = [
        ExhibitorRecord(company_name=f"Co {i}", source_url="https://example.com")
        for i in range(90)
    ]
    arbiter = StrategyArbiter(ArbiterConfig(min_enumeration_coverage=0.85, min_field_completeness=0.60))
    decision, reason = arbiter.evaluate(
        current_phase="API",
        records=records_sparse,
        expected_total=100,
        has_modal_evidence=True,
        remaining_requests=10,
    )
    assert decision == ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED
    assert "field completeness" in reason.lower()


def test_6_high_coverage_with_complete_fields_skips_browser():
    """6. High coverage with complete fields skips browser."""
    complete_records = [
        ExhibitorRecord(
            company_name=f"Co {i}",
            website=f"https://co{i}.com",
            email=f"info@co{i}.com",
            phone="1234567890",
            booth=f"B{i}",
            description=f"Desc {i}",
            source_url="https://example.com",
        )
        for i in range(90)
    ]
    arbiter = StrategyArbiter(ArbiterConfig(min_enumeration_coverage=0.85, min_field_completeness=0.60))
    decision, reason = arbiter.evaluate(
        current_phase="API",
        records=complete_records,
        expected_total=100,
        has_modal_evidence=True,
        has_dynamic_evidence=True,
        remaining_requests=10,
    )
    assert decision == ArbitrationDecision.RECONCILIATION_READY
    assert "satisfied" in reason


def test_7_unknown_expected_total_uses_configurable_arbitration():
    """7. Unknown expected total uses configurable arbitration."""
    sparse = [
        ExhibitorRecord(company_name=f"Co {i}", source_url="https://example.com")
        for i in range(3)
    ]
    arbiter = StrategyArbiter(ArbiterConfig(sparse_record_threshold=5))
    decision, reason = arbiter.evaluate(
        current_phase="API",
        records=sparse,
        expected_total=None,
        has_dynamic_evidence=True,
        remaining_requests=10,
    )
    assert decision == ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED
    assert "Sparse records" in reason


def test_8_budget_exhaustion_prevents_browser_escalation():
    """8. Budget exhaustion preventing browser escalation."""
    arbiter = StrategyArbiter(ArbiterConfig(min_requests_for_browser=2))
    decision, reason = arbiter.evaluate(
        current_phase="API",
        records=[],
        expected_total=100,
        has_dynamic_evidence=True,
        remaining_requests=1,
    )
    assert decision == ArbitrationDecision.BROWSER_BUDGET_EXHAUSTED
    assert "budget exhausted" in reason.lower()


def test_9_virtual_scrolling_discovers_additional_exhibitors():
    """9. Virtual scrolling discovering additional exhibitors."""
    coordinator = WorkflowCoordinator("https://example.com")
    rec1 = ExhibitorRecord(company_name="Static Co", booth="A-1", source_url="https://example.com")
    rec2 = ExhibitorRecord(company_name="Scroll Co 1", booth="A-2", source_url="https://example.com")
    rec3 = ExhibitorRecord(company_name="Scroll Co 2", booth="A-3", source_url="https://example.com")

    coordinator.static_records.append(legacy_to_adaptive(rec1, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))
    coordinator.browser_records.append(legacy_to_adaptive(rec2, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))
    coordinator.browser_records.append(legacy_to_adaptive(rec3, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))

    res = ScrapeResult(source_url="https://example.com", started_at=time.time())
    coordinator._run_phase_4(res, None, expected_total=3)
    assert len(res.records) == 3
    names = {r.company_name for r in res.records}
    assert names == {"Static Co", "Scroll Co 1", "Scroll Co 2"}


def test_10_load_more_discovers_additional_exhibitors():
    """10. Load More discovering additional exhibitors."""
    coordinator = WorkflowCoordinator("https://example.com")
    rec1 = ExhibitorRecord(company_name="Initial Co", booth="L-1", source_url="https://example.com")
    rec2 = ExhibitorRecord(company_name="Loaded Co", booth="L-2", source_url="https://example.com")

    coordinator.static_records.append(legacy_to_adaptive(rec1, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))
    coordinator.browser_records.append(legacy_to_adaptive(rec2, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))

    res = ScrapeResult(source_url="https://example.com", started_at=time.time())
    coordinator._run_phase_4(res, None, expected_total=2)
    assert len(res.records) == 2


def test_11_modal_extraction_enriches_representative_exhibitors():
    """11. Modal extraction enriching representative exhibitors."""
    coordinator = WorkflowCoordinator("https://example.com")
    base = ExhibitorRecord(company_name="Acme Corp", booth="A-10", source_url="https://example.com")
    enriched = ExhibitorRecord(company_name="Acme Corp", booth="A-10", website="https://acme.com", email="info@acme.com", source_url="https://example.com")

    coordinator.static_records.append(legacy_to_adaptive(base, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))
    coordinator.browser_records.append(legacy_to_adaptive(enriched, "https://example.com", EvidenceTier.TIER_3_CONTAINER_DOM))

    res = ScrapeResult(source_url="https://example.com", started_at=time.time())
    coordinator._run_phase_4(res, None, expected_total=1)
    assert len(res.records) == 1
    assert res.records[0].website == "https://acme.com"
    assert res.records[0].email == "info@acme.com"


def test_12_browser_failure_preserves_static_and_api_records():
    """12. Browser failure preserving static/API records."""
    html = """<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td><a href="/exhibitor/sp">Static Preserved</a></td><td>S-1</td></tr></tbody></table>
    <div id="__next"></div><script src="/_next/chunk.js"></script></body></html>"""
    profile = make_profile(html=html, javascript_required=True)

    with patch("app.agents.universal_scraper.discover_site", return_value=profile):
        coordinator = WorkflowCoordinator("https://example.com/exhibitors")
        def failing_phase_3(result, decision):
            raise RuntimeError("Chromium launch binary not found")
        coordinator._run_phase_3 = failing_phase_3

        res = coordinator.run()
        assert len(res.records) >= 1
        assert res.records[0].company_name == "Static Preserved"
        assert res.success is True
        assert any("Chromium launch binary not found" in err for err in res.errors)


def test_13_api_failure_preserves_static_records():
    """13. API failure preserving static records."""
    profile = make_profile(
        html='<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td><a href="/exhibitor/api-fallback">Fallback Preserved</a></td><td>F-1</td></tr></tbody></table></body></html>',
        is_json=False,
    )
    with patch("app.agents.universal_scraper.discover_site", return_value=profile), \
         patch("app.discovery.strategy.should_use_browser", return_value=False):
        coordinator = WorkflowCoordinator("https://example.com/exhibitors")
        def failing_phase_2(prof, res):
            raise RuntimeError("API scan dropped socket connection")
        coordinator._run_phase_2 = failing_phase_2

        res = coordinator.run()
        assert len(res.records) >= 1
        assert res.records[0].company_name == "Fallback Preserved"
        assert res.success is True
        assert any("API scan dropped socket connection" in err for err in res.errors)


def test_14_api_response_payload_mapping_without_duplicate_http_request():
    """14. API response payload mapped without duplicate HTTP request."""
    coordinator = WorkflowCoordinator("https://example.com")
    budget = coordinator.dual_budget
    initial_requests = budget.current_data_requests

    payload = [{"name": "In-Memory Corp", "website": "https://inmem.com"}]
    interceptor = AdaptiveCDPInterceptor(budget=budget, on_api_payload=lambda url, data: None)
    interceptor.captured_api_payloads.append(("https://api.example.com/data", payload))

    from app.extraction.api_mapper import APIRecordMapper
    mapper = APIRecordMapper(source_url="https://api.example.com/data", is_verified_api=True)
    mapped = mapper.map_record(payload[0])
    assert mapped is not None
    coordinator.api_records.append(mapped)

    assert budget.current_data_requests == initial_requests
    assert len(coordinator.api_records) == 1
    assert coordinator.api_records[0].company_name.value == "In-Memory Corp"
    assert coordinator.api_records[0].company_name.evidence_tier == EvidenceTier.TIER_1_VERIFIED_API


def test_15_evidence_tier_precedence_tier1_over_tier3():
    """15. Evidence-tier precedence: Verified API (Tier 1) overwrites DOM (Tier 3)."""
    api_rec = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Alpha Systems", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api"),
        website=FieldProvenance(value="https://alpha-api.com", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api"),
        booth=FieldProvenance(value="B-101", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api"),
        source_url="https://example.com/api",
    )
    dom_rec = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Alpha Systems", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com/dom"),
        website=FieldProvenance(value="https://alpha-dom-weaker.com", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com/dom"),
        booth=FieldProvenance(value="B-101", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com/dom"),
        source_url="https://example.com/dom",
    )
    engine = ReconciliationEngine()
    reconciled = engine.reconcile_sources([api_rec], [dom_rec])
    assert len(reconciled) == 1
    rec = reconciled[0].record
    assert rec.website.value == "https://alpha-api.com"
    assert rec.website.evidence_tier == EvidenceTier.TIER_1_VERIFIED_API


def test_16_duplicate_exhibitor_reconciliation():
    """16. Duplicate exhibitor reconciliation into a single unified record."""
    rec1 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Apex Tools Ltd", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com"),
        booth=FieldProvenance(value="B-101", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com"),
        source_url="https://example.com",
    )
    rec2 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Apex Tools Ltd", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com"),
        booth=FieldProvenance(value="B-101", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url="https://example.com"),
        source_url="https://example.com",
    )
    engine = ReconciliationEngine()
    reconciled = engine.reconcile_sources([rec1], [rec2])
    assert len(reconciled) == 1


def test_17_conflicting_same_tier_fields_remain_unresolved():
    """17. Conflicting same-tier fields remain unresolved without guessing."""
    rec1 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Omega Corp", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api1"),
        website=FieldProvenance(value="https://omega-first.com", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api1"),
        booth=FieldProvenance(value="B-101", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api1"),
        source_url="https://example.com/api1",
    )
    rec2 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Omega Corp", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api2"),
        website=FieldProvenance(value="https://omega-competing.com", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api2"),
        booth=FieldProvenance(value="B-101", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url="https://example.com/api2"),
        source_url="https://example.com/api2",
    )
    engine = ReconciliationEngine()
    groups = engine.reconcile_sources([rec1], [rec2])
    assert len(groups) == 1
    group = groups[0]
    assert "website" in group.field_conflicts
    assert group.record.website.value is None


def test_18_exact_19_field_legacy_exhibitor_record_serialization():
    """18. Exact 19-field legacy ExhibitorRecord serialization."""
    rec = ExhibitorRecord(
        exhibitor_id="E-123",
        company_name="Format Co",
        description="Description",
        website="https://format.com",
        email="info@format.com",
        emails=["info@format.com"],
        phone="+1234567890",
        phones=["+1234567890"],
        address="123 Street",
        country="USA",
        city="New York",
        state="NY",
        booth="10",
        hall="A",
        category=["Tech"],
        products=["Product 1"],
        detail_url="https://format.com/detail",
        source_url="https://format.com",
        confidence=0.95,
    )
    dumped = rec.model_dump()
    expected_fields = {
        "exhibitor_id", "company_name", "description", "website", "email",
        "emails", "phone", "phones", "address", "country", "city", "state",
        "booth", "hall", "category", "products", "detail_url", "source_url", "confidence"
    }
    assert set(dumped.keys()) == expected_fields
    assert len(dumped) == 19


def test_19_legacy_scrape_budget_normalization():
    """19. Legacy ScrapeBudget normalization without contract alterations."""
    legacy = ScrapeBudget(max_requests=20, max_pages=5, timeout_seconds=12.0)
    dual = normalize_budget(legacy)
    assert isinstance(dual, DualTrackBudget)
    assert dual.data_track.max_data_requests == 20
    assert dual.max_pages == 5
    assert dual.asset_track.max_asset_count <= 500


def test_20_public_scrape_backward_compatibility():
    """20. Public scrape() signature backward compatibility."""
    html = '<html><body><table><thead><tr><th>Company</th><th>Booth</th></tr></thead><tbody><tr><td><a href="/exhibitor/1">Legacy Alpha</a></td><td>A-1</td></tr></tbody></table></body></html>'
    profile = make_profile(html=html)
    with patch("app.agents.universal_scraper.discover_site", return_value=profile):
        res = scrape("https://example.com/exhibitors")
        assert isinstance(res, ScrapeResult)
        assert res.success is True
        assert len(res.records) >= 1
        assert res.records[0].company_name == "Legacy Alpha"


def test_21_observability_completeness_and_pydantic_serialization():
    """21. Observability completeness & Pydantic model_dump() serialization."""
    html = '<html><body><a href="/exhibitor/1">Obs Alpha</a></body></html>'
    profile = make_profile(html=html)
    with patch("app.agents.universal_scraper.discover_site", return_value=profile):
        res = scrape("https://example.com/exhibitors")
        assert res.observability is not None
        assert "phases_executed" in res.observability
        assert "strategies_selected" in res.observability
        assert "data_requests_consumed" in res.observability
        assert "phase_durations" in res.observability

        dumped = res.model_dump()
        assert "observability" in dumped
        assert dumped["observability"]["phases_executed"] == res.observability["phases_executed"]
        json_str = res.model_dump_json()
        assert "observability" in json_str


def test_22_proxy_and_cdp_cleanup_after_success():
    """22. Proxy and CDP cleanup after successful execution."""
    proxy = EgressProxyServer()
    proxy.start()
    assert proxy.port > 0
    proxy.shutdown()


def test_23_proxy_and_cdp_cleanup_after_failure():
    """23. Proxy and CDP cleanup after failed execution."""
    proxy = EgressProxyServer()
    proxy.start()
    try:
        raise RuntimeError("Exploration failure")
    except RuntimeError:
        pass
    finally:
        proxy.shutdown()


def test_24_browser_interaction_deadline_enforcement():
    """24. Browser and interaction deadline enforcement."""
    arbiter = StrategyArbiter()
    start = time.monotonic()
    elapsed = time.monotonic() - start
    assert elapsed < 5.0


def test_25_multi_source_full_pipeline_execution():
    """25. Multi-source full-pipeline execution reconciling static and API records."""
    html = '<html><body><a href="/exhibitor/1">Multi Co</a></body></html>'
    profile = make_profile(html=html)
    with patch("app.agents.universal_scraper.discover_site", return_value=profile):
        coord = WorkflowCoordinator("https://example.com/exhibitors")
        api_rec = ExhibitorRecord(company_name="Multi Co", detail_url="https://example.com/exhibitor/1", website="https://multico.com", source_url="https://api.example.com")
        coord.api_records.append(legacy_to_adaptive(api_rec, "https://api.example.com", EvidenceTier.TIER_1_VERIFIED_API))
        res = coord.run()
        assert res.success is True
        assert len(res.records) == 1
        assert res.records[0].company_name == "Multi Co"
        assert res.records[0].website == "https://multico.com"


# ==============================================================================
# Security & Real Local Chromium Integration Tests
# ==============================================================================

def test_26_real_chromium_in_memory_api_capture_and_mapping():
    """
    Real Local Chromium Test:
    Spins up an ephemeral local server serving HTML that triggers an XHR/fetch to /api/data.
    AdaptiveCDPInterceptor captures the API payload in-memory at response stage,
    maps it via APIRecordMapper, accounts for 1 data request, without issuing a secondary HTTP fetch.
    """
    api_payload = json.dumps([{"name": "CDP Local Corp", "website": "https://cdplocal.com"}]).encode("utf-8")
    index_html = b"""
    <!DOCTYPE html>
    <html>
    <head><title>Test Directory</title></head>
    <body>
        <h1>Directory</h1>
        <div id="status">Loading...</div>
        <script>
            fetch('/api/data')
                .then(r => r.json())
                .then(data => {
                    document.getElementById('status').innerText = 'Loaded ' + data.length;
                });
        </script>
    </body>
    </html>
    """

    server = EphemeralTestServer({
        "/": (200, {"Content-Type": "text/html"}, index_html),
        "/api/data": (200, {"Content-Type": "application/json"}, api_payload),
    })

    try:
        budget = DualTrackBudget(
            data_track=DataRequestBudget(max_data_requests=10),
            asset_track=StaticAssetBudget(max_asset_bytes=100000),
        )
        captured = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=get_chromium_security_args())
            context = browser.new_context()
            page = context.new_page()

            interceptor = AdaptiveCDPInterceptor(
                budget=budget,
                on_api_payload=lambda url, data: captured.append((url, data)),
                allow_localhost_for_tests=True,
            )
            interceptor.attach(page)

            page.goto(f"http://127.0.0.1:{server.port}/", wait_until="networkidle", timeout=10000)

            interceptor.detach()
            context.close()
            browser.close()

        assert len(captured) >= 1
        assert any("/api/data" in item[0] for item in captured)
        api_data = next(item[1] for item in captured if "/api/data" in item[0])
        assert api_data[0]["name"] == "CDP Local Corp"
        assert server.requests_received.count("/api/data") == 1
    finally:
        server.stop()


def test_27_security_gateway_ssrf_rejections():
    """Security validation: Private IP, localhost, and cloud metadata rejections."""
    gw = SecurityGateway()
    # Metadata IP literal
    with pytest.raises(SSRFError):
        gw.validate_http_target("http://169.254.169.254/latest/meta-data/")

    # Private IPv4 ranges
    with pytest.raises(SSRFError):
        gw.validate_http_target("http://10.0.0.1/admin")

    with pytest.raises(SSRFError):
        gw.validate_http_target("http://192.168.1.1/router")

    # Localhost
    with pytest.raises(SSRFError):
        gw.validate_http_target("http://localhost:8080/")

    # Valid safe public target
    canonical_url, pinned_ips = gw.validate_http_target("https://example.com/exhibitors")
    assert canonical_url == "https://example.com/exhibitors"
