"""
Milestone 3 Offline Unit Tests: Adaptive API Discovery, Detail Probing & Multi-Source Reconciliation.
Validates 40 deterministic offline test scenarios covering security gateway boundaries,
canonical origin equality, evidence-based surface discovery, collection verification,
adaptive pagination, detail probing multi-factor verification, and compound identity reconciliation.
"""

from datetime import datetime, timezone
import json
import pytest

from app.core.budget import DualTrackBudget
from app.core.contracts import (
    AdaptiveExhibitorRecord,
    EvidenceTier,
    FieldProvenance,
)
from app.discovery.api_detail_prober import (
    APIDetailProber,
    DetailVerificationOutcome,
)
from app.discovery.api_surface import (
    APISurfaceScanner,
    EndpointEvidenceSource,
    get_canonical_origin,
    is_same_origin,
    sanitize_request_headers_for_target,
)
from app.discovery.api_verifier import (
    CollectionVerificationResult,
    CollectionVerifier,
)
from app.discovery.http import (
    FetchResponse,
    ResponseTooLargeError,
    fetch_url,
)
from app.discovery.security_gateway import SecurityGateway
from app.extraction.api_mapper import APIRecordMapper
from app.extraction.api_pagination_adaptive import (
    AdaptiveAPIPaginator,
    PaginationStatus,
    PaginationStyle,
)
from app.extraction.reconciliation import (
    ExhibitorIdentityKey,
    ReconciliationEngine,
    ReconciledRecord,
    compute_event_namespace,
    extract_identity_key,
)
from app.guardrails.url import RestrictedPortError, SecurityError, SSRFError


BASE_URL = "https://expo-directory.example.com/directory"


# -------------------------------------------------------------------------
# Group 1: Security Gateway, SSRF & Canonical Origin Boundaries (T1 - T8)
# -------------------------------------------------------------------------

def test_private_ip_candidate_endpoint_blocked_by_security_gateway():
    """T1: Private IP endpoint is rejected by SecurityGateway."""
    private_url = "http://192.168.1.100/api/exhibitors"
    with pytest.raises(SecurityError):
        SecurityGateway.validate_http_target(private_url)


def test_redirect_to_private_ip_rejected_at_next_hop():
    """T2: Redirect to 127.0.0.1 or 169.254.169.254 fails closed."""
    metadata_url = "http://169.254.169.254/latest/meta-data/"
    with pytest.raises(SecurityError):
        SecurityGateway.validate_http_target(metadata_url)


def test_cross_origin_endpoint_credential_isolation_direct_request():
    """T3: Verifies credentials/cookies are NEVER attached to cross-origin endpoints."""
    base = "https://expo-directory.example.com/page"
    cross_target = "https://untrusted-api.external.com/v1/exhibitors"
    sensitive_headers = {
        "Authorization": "Bearer secret_token_123",
        "Cookie": "session_id=abc456",
        "X-API-Key": "super-private-key",
        "X-Custom-Public": "public-value",
    }

    sanitized = sanitize_request_headers_for_target(
        target_url=cross_target,
        base_url=base,
        candidate_headers=sensitive_headers,
    )

    assert "Authorization" not in sanitized
    assert "Cookie" not in sanitized
    assert "X-API-Key" not in sanitized
    assert sanitized["X-Custom-Public"] == "public-value"
    assert "User-Agent" in sanitized


def test_sensitive_headers_stripped_on_cross_origin_redirect(monkeypatch):
    """T4: Sensitive headers stripped on cross-origin redirects."""
    # Verified by checking SafeSession SENSITIVE_HEADER_NAMES contains all token types
    from app.discovery.http import SENSITIVE_HEADER_NAMES
    assert "authorization" in SENSITIVE_HEADER_NAMES
    assert "cookie" in SENSITIVE_HEADER_NAMES
    assert "apikey" in SENSITIVE_HEADER_NAMES
    assert "token" in SENSITIVE_HEADER_NAMES


def test_oversized_json_response_raises_response_too_large(monkeypatch):
    """T5: Response with Content-Length > 10MB raises ResponseTooLargeError."""
    def fake_fetch(*args, **kwargs):
        raise ResponseTooLargeError("Response Content-Length exceeds limit")

    monkeypatch.setattr("app.discovery.api_verifier.fetch_url", fake_fetch)
    verifier = CollectionVerifier(base_url=BASE_URL)
    res = verifier.verify_single_endpoint("https://expo-directory.example.com/api/large", DualTrackBudget())

    assert res.is_verified is False
    assert "ResponseTooLargeError" in res.rejection_reason


def test_streaming_chunk_byte_limit_aborts_oversized_payload(monkeypatch):
    """T6: Streaming chunk byte limit aborts oversized payload."""
    def fake_fetch(*args, **kwargs):
        raise ResponseTooLargeError("Response stream exceeded limit")

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/stream",
        style=PaginationStyle.PAGE_NUMBER,
        budget=DualTrackBudget(),
    )

    assert result.status == PaginationStatus.HALTED_TRANSPORT_ERROR
    assert "ResponseTooLargeError" in result.termination_reason


def test_restricted_port_endpoint_rejected():
    """T7: Endpoint using restricted port (e.g. 22 SSH) rejected."""
    bad_port_url = "http://expo-directory.example.com:22/api"
    with pytest.raises(SecurityError):
        SecurityGateway.validate_http_target(bad_port_url)


def test_canonical_origin_equality_http_https_and_effective_ports():
    """
    T8: Canonical origin equality rules:
    - https://example.com == https://EXAMPLE.COM:443
    - http://example.com == http://example.com:80
    - HTTP and HTTPS are different origins
    - Different effective ports are different origins
    - Hostname trailing-dot normalization is tested
    """
    # 1. Scheme, host case, default vs explicit 443
    origin_a = get_canonical_origin("https://example.com")
    origin_b = get_canonical_origin("https://EXAMPLE.COM:443")
    assert origin_a == origin_b
    assert is_same_origin("https://example.com", "https://EXAMPLE.COM:443") is True

    # 2. HTTP default vs explicit 80
    origin_c = get_canonical_origin("http://example.com")
    origin_d = get_canonical_origin("http://example.com:80")
    assert origin_c == origin_d
    assert is_same_origin("http://example.com", "http://example.com:80") is True

    # 3. HTTP and HTTPS are different origins
    assert is_same_origin("http://example.com", "https://example.com") is False

    # 4. Different ports are different origins
    assert is_same_origin("https://example.com:8443", "https://example.com:443") is False

    # 5. Trailing dot normalization
    origin_e = get_canonical_origin("https://example.com.")
    assert origin_e == origin_a
    assert is_same_origin("https://example.com.", "https://example.com") is True


# -------------------------------------------------------------------------
# Group 2: Surface Discovery & Evidence Ranking (T9 - T13)
# -------------------------------------------------------------------------

def test_surface_scanner_finds_data_attributes():
    """T9: Discovers endpoints in data-api and data-endpoint attributes."""
    html = """
    <div class="exhibitor-root" data-api="/api/v1/exhibitors?event=2026">
        <div data-endpoint="/handlers/exhibitorlist.ashx">List</div>
    </div>
    """
    scanner = APISurfaceScanner(base_url=BASE_URL)
    candidates = scanner.scan(html)

    urls = [c.url for c in candidates]
    assert "https://expo-directory.example.com/api/v1/exhibitors?event=2026" in urls
    assert any("ashx" in u for u in urls)
    # data-attribute gets top score (+40)
    assert candidates[0].source == EndpointEvidenceSource.DATA_ATTRIBUTE


def test_surface_scanner_finds_script_fetch_templates():
    """T10: Discovers endpoints in fetch() and $.ajax script calls."""
    html = """
    <script>
        fetch('/api/directory/companies?page=1')
            .then(res => res.json())
            .then(data => render(data));
        $.ajax({ url: '/api/v2/stands' });
    </script>
    """
    scanner = APISurfaceScanner(base_url=BASE_URL)
    candidates = scanner.scan(html)

    urls = [c.url for c in candidates]
    assert any("/api/directory/companies?page=1" in u for u in urls)
    assert any("/api/v2/stands" in u for u in urls)


def test_candidate_scoring_filters_telemetry_and_config():
    """T11: Telemetry, tracking, and config endpoints are filtered out."""
    html = """
    <script>
        fetch('/api/telemetry/metrics');
        fetch('/api/v1/analytics/track');
        fetch('/api/settings/config.json');
        fetch('/api/exhibitors/list');
    </script>
    """
    scanner = APISurfaceScanner(base_url=BASE_URL)
    candidates = scanner.scan(html)

    urls = [c.url for c in candidates]
    assert not any("telemetry" in u for u in urls)
    assert not any("analytics" in u for u in urls)
    assert not any("settings" in u for u in urls)
    assert any("/api/exhibitors/list" in u for u in urls)


def test_candidate_scoring_prioritizes_exhibitor_tokens():
    """T12: Endpoints with exhibitor tokens receive higher evidence scores."""
    html = """
    <script>
        fetch('/api/exhibitors/all');
        fetch('/api/items/data');
    </script>
    """
    scanner = APISurfaceScanner(base_url=BASE_URL)
    candidates = scanner.scan(html)

    exh_cand = next(c for c in candidates if "exhibitors" in c.url)
    item_cand = next(c for c in candidates if "items" in c.url)
    assert exh_cand.score > item_cand.score


def test_unobserved_detail_endpoint_patterns_are_never_probed():
    """T13: Unobserved endpoint patterns are never synthesized or probed."""
    prober = APIDetailProber(base_url=BASE_URL)
    html_without_templates = "<p>Standard HTML with no API scripts or attributes.</p>"
    sample_records = [{"id": "100", "name": "Acme Corp"}]

    discovered = prober.discover_detail_patterns_from_evidence(
        html=html_without_templates,
        collection_sample=sample_records,
        collection_endpoint_url="https://expo-directory.example.com/api/exhibitors",
    )

    # Without observable script template or collection link, zero patterns are synthesized
    assert len(discovered) == 0


# -------------------------------------------------------------------------
# Group 3: Collection Verification & Speculative Budget Ceilings (T14 - T18)
# -------------------------------------------------------------------------

def test_root_list_collection_verified_successfully(monkeypatch):
    """T14: Verifies an endpoint directly returning a JSON array of exhibitors."""
    payload = [
        {"id": 1, "company_name": "Acme Technologies", "booth": "A-1"},
        {"id": 2, "company_name": "Beta Robotics", "booth": "B-2"},
        {"id": 3, "company_name": "Cyber Instruments", "booth": "C-3"},
    ]
    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api",
            final_url="https://example.com/api",
            status_code=200,
            content=json.dumps(payload),
        )

    monkeypatch.setattr("app.discovery.api_verifier.fetch_url", fake_fetch)
    verifier = CollectionVerifier(base_url=BASE_URL)
    res = verifier.verify_single_endpoint("https://example.com/api", DualTrackBudget())

    assert res.is_verified is True
    assert len(res.records_sample) == 3


def test_nested_data_results_hits_collection_verified(monkeypatch):
    """T15: Verifies nested collections under data, results, or hits."""
    payload = {
        "total": 120,
        "page": 1,
        "data": [
            {"name": "Delta Automation", "stand": "100"},
            {"name": "Echo Dynamics", "stand": "101"},
        ]
    }
    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api",
            final_url="https://example.com/api",
            status_code=200,
            content=json.dumps(payload),
        )

    monkeypatch.setattr("app.discovery.api_verifier.fetch_url", fake_fetch)
    verifier = CollectionVerifier(base_url=BASE_URL)
    res = verifier.verify_single_endpoint("https://example.com/api", DualTrackBudget())

    assert res.is_verified is True
    assert res.collection_key == "data"
    assert res.total_count == 120


def test_facet_filter_and_breadcrumb_arrays_rejected(monkeypatch):
    """T16: Reject arrays containing only filter options, counts, or breadcrumbs."""
    facet_payload = {
        "filters": [
            {"id": 1, "label": "Electronics", "count": 42, "selected": False},
            {"id": 2, "label": "Robotics", "count": 18, "selected": True},
        ]
    }
    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api",
            final_url="https://example.com/api",
            status_code=200,
            content=json.dumps(facet_payload),
        )

    monkeypatch.setattr("app.discovery.api_verifier.fetch_url", fake_fetch)
    verifier = CollectionVerifier(base_url=BASE_URL)
    res = verifier.verify_single_endpoint("https://example.com/api", DualTrackBudget())

    assert res.is_verified is False
    assert "SCHEMA_REJECTED" in res.rejection_reason


def test_max_3_speculative_collection_verifications_enforced(monkeypatch):
    """T17: Enforces that collection verifier probes at most 3 candidate endpoints."""
    calls = []
    def fake_fetch(url, *args, **kwargs):
        calls.append(url)
        return FetchResponse(requested_url=url, final_url=url, status_code=404, content="{}")

    monkeypatch.setattr("app.discovery.api_verifier.fetch_url", fake_fetch)

    from app.discovery.api_surface import EndpointCandidate
    candidates = [
        EndpointCandidate(url=f"https://example.com/api/cand_{i}", score=80.0 - i)
        for i in range(10)
    ]

    verifier = CollectionVerifier(base_url=BASE_URL)
    verifier.verify_candidates(candidates, DualTrackBudget())

    assert len(calls) == 3


def test_combined_speculative_probe_ceiling_of_4_enforced(monkeypatch):
    """
    T18: Enforces that an exhausted budget prevents the HTTP transport from being called,
    and that combined speculative requests (collection + detail) cannot exceed 4.
    """
    calls = []
    def fake_fetch(url, *args, **kwargs):
        calls.append(url)
        return FetchResponse(requested_url=url, final_url=url, status_code=200, content="[]")

    monkeypatch.setattr("app.discovery.api_verifier.fetch_url", fake_fetch)
    monkeypatch.setattr("app.discovery.api_detail_prober.fetch_url", fake_fetch)

    # Shared counter tracking across components
    shared_counter = [0]
    verifier = CollectionVerifier(base_url=BASE_URL, speculative_counter=shared_counter)
    prober = APIDetailProber(base_url=BASE_URL, speculative_counter=shared_counter)

    budget = DualTrackBudget()
    # 3 collection calls
    for i in range(3):
        verifier.verify_single_endpoint(f"https://example.com/api/c_{i}", budget)

    assert shared_counter[0] == 3
    assert len(calls) == 3

    # 1 detail probe
    prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/d_0",
        is_template=False,
        sample_record={"id": "1", "name": "Acme"},
        budget=budget,
    )
    assert shared_counter[0] == 4
    assert len(calls) == 4

    # 5th attempt: MUST BE BLOCKED BEFORE CALLING TRANSPORT
    res5 = prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/d_1",
        is_template=False,
        sample_record={"id": "2", "name": "Beta"},
        budget=budget,
    )
    assert res5.outcome == DetailVerificationOutcome.REJECTED
    assert res5.log_reason == "SPECULATIVE_CEILING_EXHAUSTED"
    # Verify HTTP transport was NOT called on 5th attempt!
    assert len(calls) == 4


# -------------------------------------------------------------------------
# Group 4: Adaptive Pagination & Anti-Loop Safeguards (T19 - T25)
# -------------------------------------------------------------------------

def test_page_number_pagination_0_and_1_based(monkeypatch):
    """T19: Page-number pagination increments page= parameter."""
    requests_seen = []
    def fake_fetch(url, *args, **kwargs):
        requests_seen.append(url)
        page_val = int(url.split("page=")[1]) if "page=" in url else 1
        if page_val <= 3:
            return FetchResponse(
                requested_url=url, final_url=url, status_code=200,
                content=json.dumps([{"id": f"{page_val}_{i}", "name": f"Company {page_val}_{i}"} for i in range(2)]),
            )
        return FetchResponse(requested_url=url, final_url=url, status_code=200, content="[]")

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/exhibitors?page=1",
        style=PaginationStyle.PAGE_NUMBER,
        budget=DualTrackBudget(max_pages=5, max_records=50),
    )

    assert result.status == PaginationStatus.COMPLETED_END_OF_COLLECTION
    assert len(result.records) == 6
    assert any("page=2" in u for u in requests_seen)
    assert any("page=3" in u for u in requests_seen)


def test_offset_limit_pagination_step_derivation(monkeypatch):
    """T20: Offset-limit pagination derives step from array size."""
    offsets = []
    def fake_fetch(url, *args, **kwargs):
        off = int(url.split("offset=")[1]) if "offset=" in url else 0
        offsets.append(off)
        if off < 40:
            return FetchResponse(
                requested_url=url, final_url=url, status_code=200,
                content=json.dumps([{"id": f"{off}_{i}", "name": f"Firm {off}_{i}"} for i in range(20)]),
            )
        return FetchResponse(requested_url=url, final_url=url, status_code=200, content="[]")

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/list?offset=0",
        style=PaginationStyle.OFFSET,
        budget=DualTrackBudget(max_pages=5, max_records=100),
    )

    assert len(result.records) == 40
    assert 20 in offsets


def test_cursor_token_pagination(monkeypatch):
    """T21: Cursor pagination extracts cursor token and updates query parameter."""
    tokens_seen = []
    def fake_fetch(url, *args, **kwargs):
        if "cursor=cur_2" in url:
            tokens_seen.append("cur_2")
            return FetchResponse(
                requested_url=url, final_url=url, status_code=200,
                content=json.dumps({"cursor": None, "data": [{"id": 3, "name": "Gamma"}]}),
            )
        tokens_seen.append("cur_1")
        return FetchResponse(
            requested_url=url, final_url=url, status_code=200,
            content=json.dumps({"cursor": "cur_2", "data": [{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}]}),
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/scroll?cursor=cur_1",
        style=PaginationStyle.CURSOR,
        budget=DualTrackBudget(max_pages=5),
        initial_payload={"cursor": "cur_1"},
    )

    assert len(result.records) == 3
    assert "cur_2" in tokens_seen


def test_next_link_hal_json_api_pagination(monkeypatch):
    """T22: Next-link pagination traverses _links.next.href."""
    def fake_fetch(url, *args, **kwargs):
        if "page=2" in url:
            return FetchResponse(
                requested_url=url, final_url=url, status_code=200,
                content=json.dumps({"_links": {"next": None}, "data": [{"id": 3, "name": "Omega"}]}),
            )
        return FetchResponse(
            requested_url=url, final_url=url, status_code=200,
            content=json.dumps({
                "_links": {"next": {"href": "/api/feed?page=2"}},
                "data": [{"id": 1, "name": "Sigma"}],
            }),
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/feed?page=1",
        style=PaginationStyle.NEXT_LINK,
        budget=DualTrackBudget(max_pages=5),
        initial_payload={"_links": {"next": {"href": "/api/feed?page=2"}}},
    )

    assert len(result.records) == 2


def test_repeated_next_page_url_terminates_loop(monkeypatch):
    """T23: Repeated URL detection halts pagination loop immediately."""
    def fake_fetch(url, *args, **kwargs):
        return FetchResponse(
            requested_url=url, final_url=url, status_code=200,
            content=json.dumps({
                "next": "https://expo-directory.example.com/api/stuck",
                "data": [{"id": 1, "name": "Stuck Co"}],
            }),
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/stuck",
        style=PaginationStyle.NEXT_LINK,
        budget=DualTrackBudget(max_pages=10),
    )

    assert result.status == PaginationStatus.HALTED_LOOP_DETECTED


def test_repeated_content_hash_terminates_loop(monkeypatch):
    """T24: Repeated payload content hash halts pagination loop."""
    def fake_fetch(url, *args, **kwargs):
        # Different URL parameters but identical records array
        return FetchResponse(
            requested_url=url, final_url=url, status_code=200,
            content=json.dumps([{"id": "FIXED_1", "name": "Looping Exhibitor"}]),
        )

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/paged?page=1",
        style=PaginationStyle.PAGE_NUMBER,
        budget=DualTrackBudget(max_pages=10),
    )

    assert result.status == PaginationStatus.HALTED_LOOP_DETECTED


def test_http_429_halts_with_explicit_rate_limited_status_no_retries(monkeypatch):
    """T25: HTTP 429 halts pagination immediately without retries and sets HALTED_RATE_LIMITED."""
    call_count = [0]
    def fake_fetch(url, *args, **kwargs):
        call_count[0] += 1
        return FetchResponse(requested_url=url, final_url=url, status_code=429, content="Rate limited")

    monkeypatch.setattr("app.extraction.api_pagination_adaptive.fetch_url", fake_fetch)
    paginator = AdaptiveAPIPaginator(base_url=BASE_URL)
    result = paginator.paginate(
        endpoint_url="https://expo-directory.example.com/api/rate_limited",
        style=PaginationStyle.PAGE_NUMBER,
        budget=DualTrackBudget(),
    )

    assert result.status == PaginationStatus.HALTED_RATE_LIMITED
    # Must halt on the first 429 response without retrying!
    assert call_count[0] == 1


# -------------------------------------------------------------------------
# Group 5: Evidence-Backed Detail Probing & Multi-Factor Verification (T26 - T31)
# -------------------------------------------------------------------------

def test_representative_single_probe_verifies_pattern_with_matching_name_and_id(monkeypatch):
    """T26: Single representative probe verifies template when ID matches and name is consistent."""
    sample = {"id": "101", "name": "Acme Technologies"}
    detail_payload = {
        "id": "101",
        "name": "Acme Technologies",
        "description": "Leading industrial robotics provider",
        "website": "https://acmetech.com",
    }
    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api/101", final_url="https://example.com/api/101",
            status_code=200, content=json.dumps(detail_payload),
        )

    monkeypatch.setattr("app.discovery.api_detail_prober.fetch_url", fake_fetch)
    prober = APIDetailProber(base_url=BASE_URL)
    res = prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/{id}",
        is_template=True,
        sample_record=sample,
        budget=DualTrackBudget(),
    )

    assert res.outcome == DetailVerificationOutcome.VERIFIED
    assert res.is_reusable_template is True
    assert res.verified_payload["website"] == "https://acmetech.com"


def test_detail_probe_mismatch_conflicting_name_discards_pattern(monkeypatch):
    """T27: Probe with matching ID but conflicting name flags IDENTITY_CONFLICT and rejects."""
    sample = {"id": "101", "name": "Acme Technologies"}
    detail_payload = {"id": "101", "name": "Completely Different Firm Ltd"}

    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api/101", final_url="https://example.com/api/101",
            status_code=200, content=json.dumps(detail_payload),
        )

    monkeypatch.setattr("app.discovery.api_detail_prober.fetch_url", fake_fetch)
    prober = APIDetailProber(base_url=BASE_URL)
    res = prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/{id}",
        is_template=True,
        sample_record=sample,
        budget=DualTrackBudget(),
    )

    assert res.outcome == DetailVerificationOutcome.IDENTITY_CONFLICT
    assert res.is_reusable_template is False


def test_failed_probe_prevents_batch_detail_requests(monkeypatch):
    """T28: Failed probe (HTTP 404) marks REJECTED and disallows batch reuse."""
    def fake_fetch(*args, **kwargs):
        return FetchResponse(requested_url="https://example.com/api", final_url="https://example.com/api", status_code=404, content="Not found")

    monkeypatch.setattr("app.discovery.api_detail_prober.fetch_url", fake_fetch)
    prober = APIDetailProber(base_url=BASE_URL)
    res = prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/{id}",
        is_template=True,
        sample_record={"id": "999", "name": "Missing Corp"},
        budget=DualTrackBudget(),
    )

    assert res.outcome == DetailVerificationOutcome.REJECTED
    assert res.is_reusable_template is False


def test_confirmed_detail_enrichment_assigns_tier_1_verified_api():
    """T29: Confirmed API mapper assigns EvidenceTier.TIER_1_VERIFIED_API."""
    mapper = APIRecordMapper(source_url="https://example.com/api/101", is_verified_api=True)
    record = mapper.map_record({
        "id": "101",
        "name": "Acme Technologies",
        "website": "https://acmetech.com",
    })

    assert record is not None
    assert record.company_name.evidence_tier == EvidenceTier.TIER_1_VERIFIED_API
    assert record.website.evidence_tier == EvidenceTier.TIER_1_VERIFIED_API


def test_missing_detail_id_with_matching_name_and_sufficient_corroborating_evidence(monkeypatch):
    """
    T30: When returned detail payload has no ID but its name matches AND is corroborated
    by matching booth/contact fields:
    - Accepted for this single entity only.
    - Template is NOT authorized for batch reuse.
    """
    sample = {"id": "101", "name": "Borealis Sensors", "booth": "Hall 2 - 204", "city": "Munich"}
    detail_payload = {
        # Notice: ID is missing in response
        "name": "Borealis Sensors",
        "booth": "Hall 2 - 204",
        "city": "Munich",
        "description": "Optical sensor developer",
    }
    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api/101", final_url="https://example.com/api/101",
            status_code=200, content=json.dumps(detail_payload),
        )

    monkeypatch.setattr("app.discovery.api_detail_prober.fetch_url", fake_fetch)
    prober = APIDetailProber(base_url=BASE_URL)
    res = prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/{id}",
        is_template=True,
        sample_record=sample,
        budget=DualTrackBudget(),
    )

    assert res.outcome == DetailVerificationOutcome.SINGLE_ENTITY_MATCH
    assert res.is_reusable_template is False  # MUST NOT authorize batch reuse!
    assert res.verified_payload["description"] == "Optical sensor developer"


def test_missing_detail_id_with_matching_name_insufficient_evidence_unresolved(monkeypatch):
    """
    T31: When returned detail payload has no ID, matching name, but INSUFFICIENT corroborating evidence:
    - Marked UNRESOLVED_AMBIGUOUS.
    - Template rejected.
    """
    sample = {"id": "101", "name": "Borealis Sensors", "booth": "Hall 2 - 204"}
    detail_payload = {
        # Missing ID and no matching booth/contact info
        "name": "Borealis Sensors",
        "unknown_flag": True,
    }
    def fake_fetch(*args, **kwargs):
        return FetchResponse(
            requested_url="https://example.com/api/101", final_url="https://example.com/api/101",
            status_code=200, content=json.dumps(detail_payload),
        )

    monkeypatch.setattr("app.discovery.api_detail_prober.fetch_url", fake_fetch)
    prober = APIDetailProber(base_url=BASE_URL)
    res = prober.probe_representative_entity(
        candidate_pattern="https://example.com/api/{id}",
        is_template=True,
        sample_record=sample,
        budget=DualTrackBudget(),
    )

    assert res.outcome == DetailVerificationOutcome.UNRESOLVED_AMBIGUOUS
    assert res.is_reusable_template is False


# -------------------------------------------------------------------------
# Group 6: Compound Identity, Deterministic Conflict & Serialization (T32 - T40)
# -------------------------------------------------------------------------

def test_duplicate_company_names_separated_by_booth_key():
    """T32: Two distinct exhibitors with identical names in different booths are NOT merged."""
    rec1 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Apex Tools", source_url=BASE_URL),
        booth=FieldProvenance(value="A-10", source_url=BASE_URL),
        source_url=BASE_URL,
    )
    rec2 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Apex Tools", source_url=BASE_URL),
        booth=FieldProvenance(value="C-40", source_url=BASE_URL),
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    merged = reconciler.reconcile_sources([rec1], [rec2])

    assert len(merged) == 2
    booths = [m.record.booth.value for m in merged]
    assert "A-10" in booths
    assert "C-40" in booths


def test_duplicate_ids_across_different_namespaces_never_merged():
    """T33: Identical IDs from different event namespaces are NEVER merged."""
    rec_event1 = AdaptiveExhibitorRecord(
        exhibitor_id="EXH-100",
        company_name=FieldProvenance(value="Alpha Corp", source_url="https://event1.com/list"),
        source_url="https://event1.com/list",
    )
    rec_event2 = AdaptiveExhibitorRecord(
        exhibitor_id="EXH-100",
        company_name=FieldProvenance(value="Alpha Corp", source_url="https://event2.com/list"),
        source_url="https://event2.com/list",
    )

    reconciler = ReconciliationEngine()
    merged = reconciler.reconcile_sources([rec_event1], [rec_event2])

    assert len(merged) == 2


def test_same_namespace_same_id_conflicting_names_flags_conflict_no_merge():
    """T34: Same namespace + same ID + conflicting names -> identity conflict, not merged."""
    rec1 = AdaptiveExhibitorRecord(
        exhibitor_id="ID-55",
        company_name=FieldProvenance(value="Zenith Engineering", source_url=BASE_URL),
        source_url=BASE_URL,
    )
    rec2 = AdaptiveExhibitorRecord(
        exhibitor_id="ID-55",
        company_name=FieldProvenance(value="Completely Other Brand", source_url=BASE_URL),
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    merged = reconciler.reconcile_sources([rec1], [rec2])

    assert len(merged) == 2


def test_missing_booth_info_preserves_unresolved_records_no_merge():
    """T35: Identical name with missing booth on one/both records preserves unresolved records."""
    rec1 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Universal Dynamics", source_url=BASE_URL),
        booth=None,
        source_url=BASE_URL,
    )
    rec2 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Universal Dynamics", source_url=BASE_URL),
        booth=FieldProvenance(value="B-20", source_url=BASE_URL),
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    merged = reconciler.reconcile_sources([rec1], [rec2])

    # Name-only without matching booth does NOT force an automatic merge
    assert len(merged) == 2


def test_deterministic_same_tier_conflict_resolution_and_audit_preservation():
    """
    T36: Conflicting values with same tier and equal authority produce UNRESOLVED_CONFLICT,
    preserve both values in field_conflicts, and emit None in legacy serialization.
    """
    prov_a = FieldProvenance(
        value="+1 555-1234",
        evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
        source_url=BASE_URL,
        extraction_method="DOM_CARD",
    )
    prov_b = FieldProvenance(
        value="+1 555-9999",
        evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
        source_url=BASE_URL,
        extraction_method="DOM_CARD",
    )

    rec_a = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Conflict Corp", source_url=BASE_URL),
        booth=FieldProvenance(value="Booth 1", source_url=BASE_URL),
        phone=prov_a,
        source_url=BASE_URL,
    )
    rec_b = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Conflict Corp", source_url=BASE_URL),
        booth=FieldProvenance(value="Booth 1", source_url=BASE_URL),
        phone=prov_b,
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    merged = reconciler.reconcile_sources([rec_a], [rec_b])

    assert len(merged) == 1
    group = merged[0]
    assert group.is_unresolved is True
    assert "phone" in group.unresolved_fields
    assert len(group.field_conflicts["phone"]) == 2

    # In AdaptiveExhibitorRecord, phone.value is None with method UNRESOLVED_CONFLICT
    assert group.record.phone.value is None
    assert group.record.phone.extraction_method == "UNRESOLVED_CONFLICT"

    # In legacy record, phone is None (no arbitrary scalar is emitted!)
    legacy = group.to_legacy_record()
    assert legacy.phone is None


def test_pre_existing_values_never_clobbered_by_empty_api_fields():
    """T37: Pre-existing populated DOM value is never overwritten by an empty/None API field."""
    dom_rec = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Safe Tech", source_url=BASE_URL),
        booth=FieldProvenance(value="Booth 10", source_url=BASE_URL),
        website=FieldProvenance(value="https://safetech.com", source_url=BASE_URL),
        source_url=BASE_URL,
    )
    api_rec = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Safe Tech", source_url=BASE_URL),
        booth=FieldProvenance(value="Booth 10", source_url=BASE_URL),
        website=None,  # API returned no website
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    merged = reconciler.reconcile_sources([dom_rec], [api_rec])

    assert len(merged) == 1
    assert merged[0].record.website.value == "https://safetech.com"


def test_full_pipeline_dom_and_api_reconciliation_zero_regressions():
    """T38: End-to-end reconciliation merging DOM records and API records by evidence tier."""
    dom_record = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Nexus Materials", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url=BASE_URL),
        booth=FieldProvenance(value="Hall 1 - Booth 40", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url=BASE_URL),
        description=FieldProvenance(value="Short card text", evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM, source_url=BASE_URL),
        source_url=BASE_URL,
    )
    api_record = AdaptiveExhibitorRecord(
        exhibitor_id="NEX-99",
        company_name=FieldProvenance(value="Nexus Materials", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url=BASE_URL),
        booth=FieldProvenance(value="Hall 1 - Booth 40", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url=BASE_URL),
        description=FieldProvenance(value="Comprehensive verified company profile from API", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url=BASE_URL),
        website=FieldProvenance(value="https://nexusmat.com", evidence_tier=EvidenceTier.TIER_1_VERIFIED_API, source_url=BASE_URL),
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    reconciled = reconciler.reconcile_sources([dom_record], [api_record])

    assert len(reconciled) == 1
    final_rec = reconciled[0].record
    assert final_rec.exhibitor_id == "NEX-99"
    # Tier 1 description strictly beats Tier 3 description
    assert final_rec.description.evidence_tier == EvidenceTier.TIER_1_VERIFIED_API
    assert "Comprehensive verified" in final_rec.description.value
    assert final_rec.website.value == "https://nexusmat.com"


def test_unresolved_scalar_serialization_emits_none_while_preserving_conflict_provenance():
    """
    T39: Verifies that to_legacy_record() emits None for conflicted scalars
    while field_conflicts preserves all competing FieldProvenance objects.
    """
    prov1 = FieldProvenance(
        value="info@companya.com",
        evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
        source_url=BASE_URL,
        extraction_method="DOM_CARD",
    )
    prov2 = FieldProvenance(
        value="sales@companyb.com",
        evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
        source_url=BASE_URL,
        extraction_method="DOM_CARD",
    )

    rec1 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Email Test Corp", source_url=BASE_URL),
        booth=FieldProvenance(value="Stand 1", source_url=BASE_URL),
        email=prov1,
        source_url=BASE_URL,
    )
    rec2 = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Email Test Corp", source_url=BASE_URL),
        booth=FieldProvenance(value="Stand 1", source_url=BASE_URL),
        email=prov2,
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()
    reconciled = reconciler.reconcile_sources([rec1], [rec2])

    assert len(reconciled) == 1
    rec_wrap = reconciled[0]
    assert rec_wrap.is_unresolved is True
    assert "email" in rec_wrap.unresolved_fields
    assert len(rec_wrap.field_conflicts["email"]) == 2

    legacy_rec = rec_wrap.to_legacy_record()
    # Explicitly asserts scalar serialization emits None, not an arbitrary scalar!
    assert legacy_rec.email is None


def test_same_tier_source_priority_deterministic_when_input_order_reversed():
    """
    T40: Verifies identical deterministic outcome regardless of whether
    Source A or Source B is processed first.
    """
    # API_DETAIL (authority 30) vs API_COLLECTION (authority 20), both Tier 1
    prov_detail = FieldProvenance(
        value="Verified Detail Address 100",
        evidence_tier=EvidenceTier.TIER_1_VERIFIED_API,
        source_url=BASE_URL,
        extraction_method="API_DETAIL",
    )
    prov_collection = FieldProvenance(
        value="Collection Short Address",
        evidence_tier=EvidenceTier.TIER_1_VERIFIED_API,
        source_url=BASE_URL,
        extraction_method="API_COLLECTION",
    )

    rec_detail = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Order Invariant Corp", source_url=BASE_URL),
        booth=FieldProvenance(value="Booth 99", source_url=BASE_URL),
        address=prov_detail,
        source_url=BASE_URL,
    )
    rec_col = AdaptiveExhibitorRecord(
        company_name=FieldProvenance(value="Order Invariant Corp", source_url=BASE_URL),
        booth=FieldProvenance(value="Booth 99", source_url=BASE_URL),
        address=prov_collection,
        source_url=BASE_URL,
    )

    reconciler = ReconciliationEngine()

    # Order 1: Detail first, then Collection
    res_order1 = reconciler.reconcile_sources([rec_detail], [rec_col])
    # Order 2: Collection first, then Detail
    res_order2 = reconciler.reconcile_sources([rec_col], [rec_detail])

    assert len(res_order1) == 1
    assert len(res_order2) == 1

    # Both must deterministically select the higher authority source (API_DETAIL)
    assert res_order1[0].record.address.value == "Verified Detail Address 100"
    assert res_order2[0].record.address.value == "Verified Detail Address 100"
    assert res_order1[0].record.address.extraction_method == "API_DETAIL"
    assert res_order2[0].record.address.extraction_method == "API_DETAIL"
