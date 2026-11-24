"""
app/agents/workflow_coordinator.py
Milestone 4.4 - Unified Multi-Stage Workflow Coordinator

Integrates completed M1, M2, M3, and M4 components into a single adaptive
exhibitor extraction workflow coordinating:
- Phase 1: Deterministic Static Extraction (M1/M2)
- Phase 2: Adaptive API Discovery & Pagination (M3)
- Phase 3: Strategy Arbitration & Interactive Browser Exploration (M4.1/M4.2/M4.3)
- Phase 4: Multi-Source Reconciliation & Quality Assessment (M3/M1)
"""

import base64
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse

from app.core.budget import DataRequestBudget, DualTrackBudget, StaticAssetBudget
from app.core.contracts import (
    AdaptiveExhibitorRecord,
    EvidenceTier,
    FieldProvenance,
)
from app.discovery.api_surface import APISurfaceScanner, EndpointCandidate
from app.discovery.api_verifier import CollectionVerifier
from app.discovery.html import analyze_html
from app.discovery.http import fetch_url
from app.discovery.pagination import detect_pagination
from app.discovery.security_gateway import SecurityGateway
from app.discovery.site import discover_site
from app.extraction.api_mapper import APIRecordMapper
from app.extraction.api_records import find_record_collection
from app.extraction.api_pagination_adaptive import (
    AdaptiveAPIPaginator,
    PaginationStyle,
)
from app.extraction.deduplicator import deduplicate_with_stats
from app.extraction.detail_enricher import (
    associate_detail_urls,
    clean_global_organizer_contacts,
    enrich_records,
)
from app.extraction.dom.container_matcher import ContainerMatcher
from app.extraction.html_records import extract_html_records
from app.extraction.pagination_executor import fetch_pages
from app.extraction.reconciliation import ReconciliationEngine
from app.extraction.normalizer import normalize_record
from app.quality.validator import validate_record
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult
from app.quality import evaluate_extraction_quality

# Browser components (M4)
from app.browser.asset_manager import M4AssetAccountingManager
from app.browser.cdp_interceptor import (
    CDPFetchInterceptor,
    STATIC_ASSET_TYPES,
    MEDIA_RESOURCE_TYPES,
)
from app.browser.interactive import (
    InteractiveConfig,
    InteractiveDOMExplorer,
    ModalDetailController,
)
from app.browser.proxy import EgressProxyServer
from app.browser.security import (
    configure_browser_context,
    get_chromium_security_args,
    get_playwright_proxy_config,
    setup_websocket_restrictions,
)
from app.browser.client import DEFAULT_BROWSER_USER_AGENT

from app.agents.strategy_arbiter import (
    ArbitrationDecision,
    ArbiterConfig,
    StrategyArbiter,
)

logger = logging.getLogger(__name__)


def normalize_budget(budget: Optional[Union[DualTrackBudget, ScrapeBudget, Any]]) -> DualTrackBudget:
    """
    Normalizes incoming budget to DualTrackBudget without altering M1 contracts.
    If ScrapeBudget or None is provided, constructs a compatible DualTrackBudget.
    """
    if isinstance(budget, DualTrackBudget):
        return budget

    if isinstance(budget, ScrapeBudget):
        max_requests = getattr(budget, "max_requests", 30)
        max_pages = getattr(budget, "max_pages", 10)
        max_records = getattr(budget, "max_records", 500)
        timeout = getattr(budget, "timeout_seconds", 15.0)

        clamped_data_requests = min(500, max(1, max_requests))
        clamped_asset_count = min(500, max(1, max_requests * 5))
        clamped_timeout = min(300, max(10, int(timeout * 4)))

        return DualTrackBudget(
            max_requests=max_requests,
            max_pages=max_pages,
            max_records=max_records,
            timeout_seconds=timeout,
            data_track=DataRequestBudget(
                max_data_requests=clamped_data_requests,
                per_request_timeout_seconds=min(60.0, max(2.0, float(timeout))),
            ),
            asset_track=StaticAssetBudget(
                max_asset_count=clamped_asset_count,
                max_asset_bytes=15 * 1024 * 1024,
            ),
            overall_timeout_seconds=clamped_timeout,
        )

    return DualTrackBudget()


def legacy_to_adaptive(
    rec: ExhibitorRecord,
    source_url: str,
    tier: EvidenceTier = EvidenceTier.TIER_3_CONTAINER_DOM,
) -> AdaptiveExhibitorRecord:
    """Converts a legacy ExhibitorRecord to AdaptiveExhibitorRecord with provenance."""
    name_prov = FieldProvenance(
        value=rec.company_name,
        evidence_tier=tier,
        source_url=source_url,
        extraction_method="DOM_EXTRACTION",
    )
    desc_prov = (
        FieldProvenance(
            value=rec.description,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.description
        else None
    )
    web_prov = (
        FieldProvenance(
            value=rec.website,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.website
        else None
    )
    email_prov = (
        FieldProvenance(
            value=rec.email,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.email
        else None
    )
    phone_prov = (
        FieldProvenance(
            value=rec.phone,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.phone
        else None
    )
    addr_prov = (
        FieldProvenance(
            value=rec.address,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.address
        else None
    )
    country_prov = (
        FieldProvenance(
            value=rec.country,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.country
        else None
    )
    city_prov = (
        FieldProvenance(
            value=rec.city,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.city
        else None
    )
    state_prov = (
        FieldProvenance(
            value=rec.state,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.state
        else None
    )
    booth_prov = (
        FieldProvenance(
            value=rec.booth,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.booth
        else None
    )
    hall_prov = (
        FieldProvenance(
            value=rec.hall,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method="DOM_EXTRACTION",
        )
        if rec.hall
        else None
    )

    return AdaptiveExhibitorRecord(
        exhibitor_id=rec.exhibitor_id,
        company_name=name_prov,
        description=desc_prov,
        website=web_prov,
        email=email_prov,
        emails=rec.emails or ([] if not rec.email else [rec.email]),
        phone=phone_prov,
        phones=rec.phones or ([] if not rec.phone else [rec.phone]),
        address=addr_prov,
        country=country_prov,
        city=city_prov,
        state=state_prov,
        booth=booth_prov,
        hall=hall_prov,
        category=rec.category or [],
        products=rec.products or [],
        detail_url=rec.detail_url,
        source_url=source_url,
    )


class AdaptiveCDPInterceptor(CDPFetchInterceptor):
    """
    Subclasses M4.2 CDPFetchInterceptor to support in-memory API response delivery (Req 7).
    Avoids duplicate network requests by intercepting JSON XHR/Fetch payloads in memory.
    """

    def __init__(
        self,
        budget: DualTrackBudget,
        asset_manager: Optional[M4AssetAccountingManager] = None,
        security_gateway: Optional[SecurityGateway] = None,
        proxy_server: Optional[object] = None,
        on_api_payload: Optional[Any] = None,
        allow_localhost_for_tests: bool = False,
    ):
        super().__init__(
            budget=budget,
            asset_manager=asset_manager,
            security_gateway=security_gateway,
            proxy_server=proxy_server,
            allow_localhost_for_tests=allow_localhost_for_tests,
        )
        self.on_api_payload = on_api_payload
        self.captured_api_payloads: List[Tuple[str, Any]] = []

    def attach(self, page) -> None:
        """Attaches CDP session with XHR/Fetch response interception enabled."""
        with self._lock:
            if self._is_attached:
                return

            self._page = page
            context = page.context
            self._cdp_session = context.new_cdp_session(page)

            self._cdp_session.on("Fetch.requestPaused", self._on_request_paused)
            self._cdp_session.on("Fetch.authRequired", self._on_auth_required)

            # Patterns: Request stage for all, Response stage for Scripts, Stylesheets, XHR, and Fetch
            patterns = [
                {"urlPattern": "*", "requestStage": "Request"},
                {"urlPattern": "*", "requestStage": "Response", "resourceType": "Script"},
                {"urlPattern": "*", "requestStage": "Response", "resourceType": "Stylesheet"},
                {"urlPattern": "*", "requestStage": "Response", "resourceType": "XHR"},
                {"urlPattern": "*", "requestStage": "Response", "resourceType": "Fetch"},
            ]
            self._cdp_session.send("Fetch.enable", {
                "patterns": patterns,
                "handleAuthRequests": True,
            })
            self._is_attached = True
            self._page.on("close", lambda p: self.detach())

    def _handle_response_stage(self, event: dict) -> None:
        from app.browser.cdp_interceptor import REDIRECT_STATUS_CODES
        req_id = event["requestId"]
        status = event.get("responseStatusCode", 200)
        resource_type = event.get("resourceType", "")
        req_data = event.get("request", {})
        url = req_data.get("url", "")
        response_headers = event.get("responseHeaders", [])

        # Pass HTTP Redirects directly to base interceptor for safe validation
        if status in REDIRECT_STATUS_CODES:
            super()._handle_response_stage(event)
            return

        # Check if XHR or Fetch response
        if resource_type in {"XHR", "Fetch"}:
            is_json = False
            for h in response_headers:
                if h.get("name", "").lower() == "content-type" and "json" in h.get("value", "").lower():
                    is_json = True
                    break

            if is_json and self._cdp_session:
                try:
                    res = self._cdp_session.send("Fetch.getResponseBody", {"requestId": req_id})
                    body_text = res.get("body", "")
                    if res.get("base64Encoded", False):
                        body_text = base64.b64decode(body_text).decode("utf-8", errors="replace")
                    
                    # Memory bounded: enforce 5MB maximum body payload
                    if len(body_text) <= 5 * 1024 * 1024:
                        parsed_json = json.loads(body_text)
                        # Bounded memory: limit in-memory stored payloads to 50
                        if len(self.captured_api_payloads) < 50:
                            self.captured_api_payloads.append((url, parsed_json))
                        if self.on_api_payload:
                            self.on_api_payload(url, parsed_json)
                    else:
                        logger.warning("Captured in-memory API response exceeded 5MB memory limit: %s", url)
                except Exception as exc:
                    logger.debug("Failed reading in-memory API response for %s: %s", url, exc)

            self._continue_request(req_id, stage="response")
            return

        super()._handle_response_stage(event)


class WorkflowCoordinator:
    """
    Unified multi-stage workflow coordinator for universal exhibitor extraction.
    Executes Phase 1 (Static) -> Phase 2 (Adaptive API) -> Phase 3 (Browser) -> Phase 4 (Reconciliation).
    """

    def __init__(
        self,
        url: str,
        budget: Optional[Union[DualTrackBudget, ScrapeBudget]] = None,
        arbiter_config: Optional[ArbiterConfig] = None,
        browser_client: Optional[Any] = None,
    ):
        self.original_url = url
        self.dual_budget = normalize_budget(budget)
        self.raw_budget = budget or ScrapeBudget()
        self.arbiter = StrategyArbiter(arbiter_config)
        self.browser_client = browser_client

        # Record storage per phase
        self.static_records: List[AdaptiveExhibitorRecord] = []
        self.api_records: List[AdaptiveExhibitorRecord] = []
        self.browser_records: List[AdaptiveExhibitorRecord] = []
        self.final_reconciled_records: List[AdaptiveExhibitorRecord] = []

        # Observability state
        self.observability: Dict[str, Any] = {
            "phases_executed": [],
            "strategies_selected": [],
            "browser_escalation_reason": None,
            "static_record_count": 0,
            "api_record_count": 0,
            "browser_record_count": 0,
            "reconciled_record_count": 0,
            "expected_total": None,
            "enumeration_coverage": None,
            "field_completeness": 0.0,
            "data_requests_consumed": 0,
            "assets_consumed": 0,
            "browser_interaction_counts": {
                "scrolls": 0,
                "load_more_clicks": 0,
                "show_more_clicks": 0,
                "modals_inspected": 0,
            },
            "phase_durations": {},
            "errors": [],
            "skipped_strategies": [],
        }

    @property
    def remaining_data_requests(self) -> int:
        return max(0, self.dual_budget.data_track.max_data_requests - self.dual_budget.current_data_requests)

    def run(self) -> ScrapeResult:
        """Runs the unified multi-stage workflow and produces a ScrapeResult."""
        started_at = datetime.now(timezone.utc)
        result = ScrapeResult(
            source_url=self.original_url,
            final_url=self.original_url,
            started_at=started_at,
        )

        try:
            # -------------------------------------------------------------
            # Phase 1: Deterministic Static Extraction
            # -------------------------------------------------------------
            p1_start = time.monotonic()
            self.observability["phases_executed"].append("PHASE_1_STATIC")
            from app.core.progress import progress_tracker
            progress_tracker.update(
                phase="DISCOVERY",
                message=f"Analyzing directory structure and pagination signals...",
                percent=10,
                log_entry=f"Starting analysis for: {self.original_url}",
            )
            profile, static_legacy_records, has_dynamic, has_modal, exp_total = self._run_phase_1(result)
            self.observability["phase_durations"]["PHASE_1_STATIC"] = round(time.monotonic() - p1_start, 4)

            # -------------------------------------------------------------
            # Phase 2: Adaptive API Discovery & Pagination
            # -------------------------------------------------------------
            p2_start = time.monotonic()
            self.observability["phases_executed"].append("PHASE_2_API")
            api_candidates_found = self._run_phase_2(profile, result)
            self.observability["phase_durations"]["PHASE_2_API"] = round(time.monotonic() - p2_start, 4)

            # -------------------------------------------------------------
            # Phase 3: Strategy Arbitration & Interactive Browser Exploration
            # -------------------------------------------------------------
            p3_start = time.monotonic()
            all_collected_records = self.api_records + self.static_records
            all_raw = [r.to_legacy_record() for r in all_collected_records]

            # Unpack DualTrackBudget.is_exhausted() properly: (is_exhausted, reason)
            budget_exhausted, budget_reason = self.dual_budget.is_exhausted()

            remaining_reqs = max(0, self.dual_budget.data_track.max_data_requests - self.dual_budget.current_data_requests)
            remaining_bytes = max(0, self.dual_budget.asset_track.max_asset_bytes - self.dual_budget.current_asset_bytes)

            if self.static_strategy == "DETAIL_PAGE":
                decision = ArbitrationDecision.RECONCILIATION_READY
                reason = "Single exhibitor detail page already extracted."
            else:
                decision, reason = self.arbiter.evaluate(
                    current_phase="API",
                    records=all_raw,
                    expected_total=exp_total,
                    has_api_candidates=api_candidates_found,
                    api_pagination_pending=False,
                    has_dynamic_evidence=has_dynamic,
                    has_modal_evidence=has_modal,
                    remaining_requests=remaining_reqs,
                    remaining_asset_bytes=remaining_bytes,
                    is_budget_exhausted=budget_exhausted,
                )

            self.observability["strategies_selected"].append(decision.value)
            self.observability["browser_escalation_reason"] = reason

            if decision in {
                ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED,
                ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED,
            }:
                self.observability["phases_executed"].append("PHASE_3_BROWSER")
                self._run_phase_3(result, decision)
            else:
                self.observability["skipped_strategies"].append(
                    f"BROWSER_SKIPPED:{decision.value}"
                )

            self.observability["phase_durations"]["PHASE_3_BROWSER"] = round(time.monotonic() - p3_start, 4)

            # -------------------------------------------------------------
            # Phase 4: Multi-Source Reconciliation & Quality Assessment
            # -------------------------------------------------------------
            p4_start = time.monotonic()
            self.observability["phases_executed"].append("PHASE_4_RECONCILIATION")
            self._run_phase_4(result, profile, exp_total)
            self.observability["phase_durations"]["PHASE_4_RECONCILIATION"] = round(time.monotonic() - p4_start, 4)

        except Exception as exc:
            logger.error("WorkflowCoordinator execution error: %s", exc, exc_info=True)
            result.errors.append(str(exc))
            self.observability["errors"].append(str(exc))
            # Emergency fallback: salvage any extracted records
            if not result.records:
                salvage = [r.to_legacy_record() for r in (self.api_records + self.browser_records + self.static_records)]
                if salvage:
                    result.records = salvage
                    result.success = True

        finally:
            finished_at = datetime.now(timezone.utc)
            result.finished_at = finished_at
            result.duration_seconds = round((finished_at - started_at).total_seconds(), 4)
            result.requests_made = self.dual_budget.current_data_requests
            self.observability["data_requests_consumed"] = self.dual_budget.current_data_requests
            self.observability["assets_consumed"] = self.dual_budget.current_asset_count

            # Attach observability dictionary to result ensuring full Pydantic model_dump() serialization
            result.observability = self.observability

        return result

    # -------------------------------------------------------------------------
    # Phase 1: Deterministic Static Extraction
    # -------------------------------------------------------------------------
    def _run_phase_1(
        self,
        result: ScrapeResult,
    ) -> Tuple[Any, List[ExhibitorRecord], bool, bool, Optional[int]]:
        """Executes Phase 1 static analysis and extraction."""
        import sys
        universal_scraper_mod = sys.modules.get("app.agents.universal_scraper")
        discover_fn = getattr(universal_scraper_mod, "discover_site", discover_site) if universal_scraper_mod else discover_site

        profile = discover_fn(self.original_url)
        self.profile = profile
        self.dual_budget.record_data_request()
        result.final_url = profile.url

        from app.discovery.strategy import choose_strategy, should_use_browser
        self.static_strategy = choose_strategy(profile)

        initial_html = profile.initial_content or ""
        expected_total = self._detect_expected_total(initial_html)
        self.observability["expected_total"] = expected_total

        # Detect dynamic SPA evidence
        has_dynamic = should_use_browser(profile, result) or bool(
            "/_next/" in initial_html.lower()
            or "/static/chunks/" in initial_html.lower()
            or 'id="__next"' in initial_html.lower()
            or "data-reactroot" in initial_html.lower()
            or "ng-version" in initial_html.lower()
            or '<app-root' in initial_html.lower()
            or 'v-cloak' in initial_html.lower()
            or getattr(profile, "javascript_required", False)
            or getattr(profile, "site_type", "") in {"JAVASCRIPT", "BROWSER"}
        )

        # Detect modal trigger evidence
        has_modal = bool(
            'data-toggle="modal"' in initial_html.lower()
            or 'data-bs-toggle="modal"' in initial_html.lower()
            or 'data-target="#' in initial_html.lower()
            or 'role="dialog"' in initial_html.lower()
            or 'class="modal' in initial_html.lower()
            or 'modal-trigger' in initial_html.lower()
        )

        raw_html_records: List[ExhibitorRecord] = []

        # Case 1: Single exhibitor detail page (Swapcard or Generic / MapYourShow / CFM / SPA)
        is_single_detail_page = bool(
            re.search(r"/(?:exhibitor|company|profile)/[A-Za-z0-9_=-]+", self.original_url, re.I)
            or re.search(r"(?:exhibitor-details?|company-details?|profile-details?)\.[a-z]+", self.original_url, re.I)
            or "exhid=" in self.original_url.lower()
            or "exhibitorid=" in self.original_url.lower()
        )
        if is_single_detail_page:
            single_rec = None
            if universal_scraper_mod and hasattr(universal_scraper_mod, "_extract_swapcard_single_exhibitor"):
                single_rec = universal_scraper_mod._extract_swapcard_single_exhibitor(initial_html, self.original_url)
            if not single_rec and universal_scraper_mod and hasattr(universal_scraper_mod, "_extract_generic_single_exhibitor"):
                single_rec = universal_scraper_mod._extract_generic_single_exhibitor(
                    initial_html,
                    self.original_url,
                    browser_client=self.browser_client,
                    budget=self.raw_budget,
                )
            if single_rec:
                self.static_strategy = "DETAIL_PAGE"
                self.static_records.append(legacy_to_adaptive(single_rec, self.original_url, EvidenceTier.TIER_3_CONTAINER_DOM))
                self.observability["static_record_count"] = 1
                result.pages_scraped = 1
                return profile, [single_rec], False, False, 1

        # Case 2: Swapcard GraphQL directory
        elif "/exhibitors/" in self.original_url.lower() and (
            "Core_EventExhibitorListView" in initial_html
            or "swapcard" in self.original_url.lower()
            or "cphieventplanner" in self.original_url.lower()
        ):
            if universal_scraper_mod and hasattr(universal_scraper_mod, "_scrape_swapcard_directory"):
                dummy_result = ScrapeResult(source_url=self.original_url, started_at=datetime.now(timezone.utc))
                if universal_scraper_mod._scrape_swapcard_directory(self.original_url, profile, dummy_result, self.raw_budget):
                    for r in dummy_result.records:
                        self.api_records.append(legacy_to_adaptive(r, self.original_url, EvidenceTier.TIER_1_VERIFIED_API))
                    self.observability["api_record_count"] = len(self.api_records)
                    result.pages_scraped = dummy_result.pages_scraped
                    return profile, dummy_result.records, False, False, len(dummy_result.records)

        # Case 2b: MMIConnect GraphQL catalogue directory
        elif "mmiconnect" in self.original_url.lower() and "/catalogue/" in self.original_url.lower():
            if universal_scraper_mod and hasattr(universal_scraper_mod, "_scrape_mmiconnect_directory"):
                dummy_result = ScrapeResult(source_url=self.original_url, started_at=datetime.now(timezone.utc))
                if universal_scraper_mod._scrape_mmiconnect_directory(self.original_url, profile, dummy_result, self.raw_budget):
                    for r in dummy_result.records:
                        self.api_records.append(legacy_to_adaptive(r, self.original_url, EvidenceTier.TIER_1_VERIFIED_API))
                    self.observability["api_record_count"] = len(self.api_records)
                    result.pages_scraped = dummy_result.pages_scraped
                    return profile, dummy_result.records, False, False, len(dummy_result.records)

        # Case 3: IFRAME extraction
        elif getattr(profile, "iframe_urls", None):
            self.static_strategy = "IFRAME"
            for iframe_url in profile.iframe_urls:
                if self.dual_budget.current_data_requests >= getattr(self.raw_budget, "max_requests", 30):
                    break
                fetch_fn = getattr(universal_scraper_mod, "fetch_url", fetch_url) if universal_scraper_mod else fetch_url
                try:
                    iframe_resp = fetch_fn(iframe_url, timeout=getattr(self.raw_budget, "timeout_seconds", 15.0))
                    self.dual_budget.record_data_request()
                except Exception as exc:
                    result.errors.append(f"Failed to fetch iframe {iframe_url}: {exc}")
                    continue

                content = iframe_resp.content if hasattr(iframe_resp, "content") else (iframe_resp.get("content", "") if isinstance(iframe_resp, dict) else "")
                final_url = iframe_resp.final_url if hasattr(iframe_resp, "final_url") else (iframe_resp.get("url", iframe_url) if isinstance(iframe_resp, dict) else iframe_url)

                is_json_iframe = False
                iframe_payload = None
                try:
                    iframe_payload = json.loads(content)
                    is_json_iframe = True
                except Exception:
                    pass

                if is_json_iframe and iframe_payload is not None:
                    raw_items = iframe_payload if isinstance(iframe_payload, list) else (
                        iframe_payload.get("items") or iframe_payload.get("data") or iframe_payload.get("results") or []
                    )
                    for item in raw_items:
                        if isinstance(item, dict):
                            self.static_records.append(
                                legacy_to_adaptive(
                                    ExhibitorRecord(company_name=item.get("name") or item.get("title", ""), source_url=final_url),
                                    final_url,
                                    EvidenceTier.TIER_1_VERIFIED_API,
                                )
                            )
                            if len(self.static_records) >= self.dual_budget.max_records:
                                break
                    result.pages_scraped = 1
                else:
                    iframe_recs = extract_html_records(content, final_url)
                    if iframe_recs:
                        for r in iframe_recs:
                            self.static_records.append(legacy_to_adaptive(r, final_url, EvidenceTier.TIER_3_CONTAINER_DOM))
                            if len(self.static_records) >= self.dual_budget.max_records:
                                break
                        result.pages_scraped = 1

                        from app.discovery.html import analyze_html
                        from app.discovery.pagination import detect_pagination
                        iframe_html_info = analyze_html(content, final_url)
                        iframe_pagination_links = [
                            link["url"] for link in iframe_html_info.get("links", [])
                        ]
                        iframe_pagination_info = detect_pagination(
                            final_url,
                            iframe_pagination_links,
                        )
                        if (
                            iframe_pagination_info.get("has_pagination")
                            and iframe_pagination_info.get("signals")
                            and len(self.static_records) < self.dual_budget.max_records
                        ):
                            signal = iframe_pagination_info["signals"][0]
                            param = signal.get("parameter")
                            path_pat = signal.get("path_pattern")
                            tot_pages = signal.get("total_pages")
                            if param:
                                fetch_kwargs = {}
                                if path_pat is not None:
                                    fetch_kwargs["path_pattern"] = path_pat
                                if tot_pages is not None:
                                    fetch_kwargs["total_pages"] = tot_pages
                                if signal.get("additional_query_params"):
                                    fetch_kwargs["additional_query_params"] = signal["additional_query_params"]
                                for page_dict in fetch_pages(
                                    final_url,
                                    param,
                                    start_page=2,
                                    budget=self.raw_budget,
                                    **fetch_kwargs,
                                ):
                                    page_recs = extract_html_records(page_dict["content"], page_dict["url"])
                                    if not page_recs:
                                        break
                                    if page_dict.get("content"):
                                        associate_detail_urls(page_recs, page_dict["content"], page_dict["url"])
                                    self.dual_budget.record_data_request()
                                    result.pages_scraped += 1
                                    for r in page_recs:
                                        self.static_records.append(legacy_to_adaptive(r, page_dict["url"], EvidenceTier.TIER_3_CONTAINER_DOM))
                                        if len(self.static_records) >= self.dual_budget.max_records:
                                            break
                                    if len(self.static_records) >= self.dual_budget.max_records:
                                        break
                                    if result.pages_scraped >= getattr(self.raw_budget, "max_pages", 10):
                                        self.budget_limited = True
                                        break
            if self.static_records:
                self.observability["static_record_count"] = len(self.static_records)
                return profile, [r.to_legacy_record() for r in self.static_records], False, False, len(self.static_records)

        # Standard HTML record extraction (only if not a pure JSON endpoint and not an iframe host shell)
        if not profile.is_json and self.static_strategy != "IFRAME":
            raw_html_records = extract_html_records(initial_html, profile.url)
            if raw_html_records:
                if initial_html:
                    associate_detail_urls(raw_html_records, initial_html, profile.url)
                for r in raw_html_records:
                    self.static_records.append(legacy_to_adaptive(r, profile.url, EvidenceTier.TIER_3_CONTAINER_DOM))
                result.pages_scraped = 1
                from app.core.progress import progress_tracker
                progress_tracker.update(
                    phase="EXTRACTION",
                    message=f"Page 1: Found {len(raw_html_records)} exhibitors",
                    percent=20,
                    pages_scraped=1,
                    records_found=len(self.static_records),
                    log_entry=f"Page 1: Extracted {len(raw_html_records)} exhibitors",
                )

            # Check HTML pagination if configured
            if profile.has_pagination and profile.pagination_signals:
                signal = profile.pagination_signals[0]
                parameter = signal.get("parameter")
                path_pattern = signal.get("path_pattern")
                total_pages = signal.get("total_pages")
                step = signal.get("step", 1)

                if parameter and self.remaining_data_requests > 0:
                    fetch_kwargs = {}
                    if path_pattern is not None:
                        fetch_kwargs["path_pattern"] = path_pattern
                    if total_pages is not None:
                        fetch_kwargs["total_pages"] = total_pages
                    if step > 1:
                        fetch_kwargs["step"] = step
                    if signal.get("additional_query_params"):
                        fetch_kwargs["additional_query_params"] = signal["additional_query_params"]

                    for page_dict in fetch_pages(
                        profile.url,
                        parameter,
                        start_page=2,
                        budget=self.raw_budget,
                        **fetch_kwargs,
                    ):
                        page_recs = extract_html_records(page_dict["content"], page_dict["url"])
                        if not page_recs:
                            break

                        if page_dict.get("content"):
                            associate_detail_urls(page_recs, page_dict["content"], page_dict["url"])

                        self.dual_budget.record_data_request()
                        result.pages_scraped += 1

                        if result.pages_scraped >= getattr(self.raw_budget, "max_pages", 10):
                            self.budget_limited = True

                        existing_legacy = [r.to_legacy_record() for r in self.static_records]
                        new_recs = (
                            universal_scraper_mod._collect_new_records(page_recs, existing_legacy)
                            if universal_scraper_mod and hasattr(universal_scraper_mod, "_collect_new_records")
                            else page_recs
                        )
                        if not new_recs and page_recs:
                            break

                        remaining = self.dual_budget.max_records - len(self.static_records)
                        if remaining <= 0:
                            break
                        for r in new_recs[:remaining]:
                            self.static_records.append(legacy_to_adaptive(r, page_dict["url"], EvidenceTier.TIER_3_CONTAINER_DOM))

                        from app.core.progress import progress_tracker
                        progress_tracker.update(
                            phase="PAGINATION",
                            message=f"Scraped page {result.pages_scraped} ({len(self.static_records)} exhibitors found)",
                            percent=20 + min(35, result.pages_scraped * 3),
                            pages_scraped=result.pages_scraped,
                            records_found=len(self.static_records),
                            log_entry=f"Page {result.pages_scraped}: +{len(new_recs)} exhibitors (Total: {len(self.static_records)})",
                        )

                        if len(self.static_records) >= self.dual_budget.max_records:
                            break
                        if result.pages_scraped >= getattr(self.raw_budget, "max_pages", 10):
                            self.budget_limited = True
                            break

        self.observability["static_record_count"] = len(self.static_records)
        return profile, raw_html_records, has_dynamic, has_modal, expected_total

    def _detect_expected_total(self, html: str) -> Optional[int]:
        """Detects expected exhibitor total from count strings in HTML."""
        patterns = [
            r'["\']?found_posts["\']?\s*:\s*(\d+)',
            r'(?:showing|found|total)\s+(?:\d+\s*[-–]\s*\d+\s+of\s+)?(\d+)\s*(?:exhibitors|companies|results|items|participants)',
            r'(\d+)\s+(?:exhibitors|companies|participants)\s+(?:found|available)',
            r'total_count["\']?\s*:\s*(\d+)',
        ]
        for pat in patterns:
            m = re.search(pat, html, re.IGNORECASE)
            if m:
                try:
                    val = int(m.group(1))
                    if 1 <= val <= 50000:
                        return val
                except ValueError:
                    continue
        return None

    # -------------------------------------------------------------------------
    # Phase 2: Adaptive API Discovery & Pagination
    # -------------------------------------------------------------------------
    def _run_phase_2(self, profile: Any, result: ScrapeResult) -> bool:
        """
        Executes Phase 2 API extraction:
        - Evaluates profile.is_json and profile.api_candidates.
        - Scans static HTML via M3 APISurfaceScanner.
        - Verifies candidates via CollectionVerifier or verify_api.
        - Executes adaptive pagination within shared request budget.
        - Maps raw payloads to AdaptiveExhibitorRecord instances.
        """
        import sys
        universal_scraper_mod = sys.modules.get("app.agents.universal_scraper")
        initial_html = profile.initial_content or ""

        # Case A: Profile is direct JSON
        if profile.is_json and profile.initial_content:
            try:
                parsed_payload = json.loads(profile.initial_content)
                records = []
                if universal_scraper_mod and hasattr(universal_scraper_mod, "extract_api_records"):
                    records = universal_scraper_mod.extract_api_records(parsed_payload, profile.url)
                if records:
                    result.pages_scraped = 1
                    for r in records:
                        self.api_records.append(legacy_to_adaptive(r, profile.url, EvidenceTier.TIER_1_VERIFIED_API))

                    # Deterministic API Pagination
                    if universal_scraper_mod and hasattr(universal_scraper_mod, "determine_api_pagination") and hasattr(universal_scraper_mod, "fetch_api_pages"):
                        pagination_config = universal_scraper_mod.determine_api_pagination(
                            endpoint=profile.url,
                            initial_payload=parsed_payload,
                            pagination_signals=profile.pagination_signals if profile.has_pagination else None,
                            records_count=len(records),
                        )
                        param = pagination_config["parameter"]
                        step = pagination_config["step"]
                        start_page = pagination_config["start_page"]
                        raw_total = pagination_config.get("total_pages")
                        total_pages = min(raw_total, self.dual_budget.max_pages) if raw_total else self.dual_budget.max_pages

                        for page_dict in universal_scraper_mod.fetch_api_pages(
                            profile.url,
                            param,
                            budget=self.raw_budget,
                            start_page=start_page,
                            step=step,
                            max_requests=self.remaining_data_requests,
                        ):
                            self.dual_budget.record_data_request()
                            if not page_dict.get("valid_json"):
                                break
                            p_recs = universal_scraper_mod.extract_api_records(page_dict["payload"], profile.url)
                            if not p_recs:
                                break
                            existing_api = [r.to_legacy_record() for r in self.api_records]
                            new_recs = (
                                universal_scraper_mod._collect_new_records(p_recs, existing_api)
                                if hasattr(universal_scraper_mod, "_collect_new_records")
                                else p_recs
                            )
                            if not new_recs and p_recs:
                                break
                            remaining = self.dual_budget.max_records - len(self.api_records)
                            if remaining <= 0:
                                break
                            for pr in new_recs[:remaining]:
                                self.api_records.append(legacy_to_adaptive(pr, profile.url, EvidenceTier.TIER_1_VERIFIED_API))
                            result.pages_scraped += 1
                            if len(self.api_records) >= self.dual_budget.max_records:
                                break
                            if result.pages_scraped >= total_pages:
                                break

                    self.observability["api_record_count"] = len(self.api_records)
                    return True
            except Exception as exc:
                logger.debug("Phase 2 profile.is_json handling error: %s", exc)

        # Case B: Discovered profile.api_candidates
        if getattr(profile, "has_api_candidates", False) and getattr(profile, "api_candidates", None):
            verified_candidates = []
            if universal_scraper_mod and hasattr(universal_scraper_mod, "verify_api"):
                for cand in profile.api_candidates:
                    if self.dual_budget.current_data_requests >= getattr(self.raw_budget, "max_requests", 30):
                        break
                    self.dual_budget.record_data_request()
                    verification = universal_scraper_mod.verify_api(cand.url)
                    if verification.get("valid") and verification.get("payload") is not None:
                        verified_candidates.append((cand.url, verification.get("payload")))

                if verified_candidates and hasattr(universal_scraper_mod, "rank_api_candidates"):
                    ranked = universal_scraper_mod.rank_api_candidates(verified_candidates)
                    valid_ranked = [item for item in ranked if item.get("valid_exhibitor_api")]
                    if valid_ranked:
                        endpoint = valid_ranked[0]["url"]
                        init_payload = valid_ranked[0]["payload"]
                        records = universal_scraper_mod.extract_api_records(init_payload, endpoint)
                        result.pages_scraped = 1
                        for r in records:
                            self.api_records.append(legacy_to_adaptive(r, endpoint, EvidenceTier.TIER_1_VERIFIED_API))

                        if records and hasattr(universal_scraper_mod, "determine_api_pagination"):
                            pagination_config = universal_scraper_mod.determine_api_pagination(
                                endpoint=endpoint,
                                initial_payload=init_payload,
                                pagination_signals=profile.pagination_signals if profile.has_pagination else None,
                                records_count=len(records),
                            )
                            param = pagination_config["parameter"]
                            step = pagination_config["step"]
                            start_page = pagination_config["start_page"]
                            raw_total = pagination_config.get("total_pages")
                            total_pages = min(raw_total, self.dual_budget.max_pages) if raw_total else self.dual_budget.max_pages

                            for page_dict in universal_scraper_mod.fetch_api_pages(
                                endpoint,
                                param,
                                budget=self.raw_budget,
                                start_page=start_page,
                                step=step,
                                max_requests=self.remaining_data_requests,
                            ):
                                self.dual_budget.record_data_request()
                                if not page_dict.get("valid_json"):
                                    break
                                p_recs = universal_scraper_mod.extract_api_records(page_dict["payload"], endpoint)
                                if not p_recs:
                                    break
                                existing_api = [r.to_legacy_record() for r in self.api_records]
                                new_recs = (
                                    universal_scraper_mod._collect_new_records(p_recs, existing_api)
                                    if hasattr(universal_scraper_mod, "_collect_new_records")
                                    else p_recs
                                )
                                if not new_recs and p_recs:
                                    break
                                remaining = self.dual_budget.max_records - len(self.api_records)
                                if remaining <= 0:
                                    break
                                for pr in new_recs[:remaining]:
                                    self.api_records.append(legacy_to_adaptive(pr, endpoint, EvidenceTier.TIER_1_VERIFIED_API))
                                result.pages_scraped += 1
                                if len(self.api_records) >= self.dual_budget.max_records:
                                    break
                                if result.pages_scraped >= total_pages:
                                    break
                                if result.pages_scraped >= total_pages:
                                    break
                                if result.pages_scraped >= total_pages:
                                    break

                        self.observability["api_record_count"] = len(self.api_records)
                        return True

        # Case C: Adaptive M3 API Surface Scanner
        scanner = APISurfaceScanner(profile.url)
        candidates = scanner.scan(initial_html)

        if not candidates:
            return False

        verifier = CollectionVerifier(base_url=profile.url, budget=self.dual_budget)
        verified_candidates = []

        for cand in candidates:
            exhausted, _ = self.dual_budget.is_exhausted()
            if exhausted:
                break
            v_res = verifier.verify_endpoint(cand, page_url=profile.url, budget=self.dual_budget)
            if v_res.is_verified:
                verified_candidates.append((cand, v_res))

        if not verified_candidates:
            return False

        paginator = AdaptiveAPIPaginator(base_url=profile.url)
        for cand, v_res in verified_candidates:
            exhausted, _ = self.dual_budget.is_exhausted()
            if exhausted:
                break

            style = PaginationStyle.PAGE_NUMBER
            if "offset" in cand.url.lower():
                style = PaginationStyle.OFFSET

            pag_result = paginator.paginate(
                endpoint_url=cand.url,
                style=style,
                budget=self.dual_budget,
                initial_records=v_res.sample_records or [],
                initial_payload=v_res.payload if isinstance(v_res.payload, dict) else None,
            )

            result.pages_scraped += pag_result.pages_fetched

            mapper = APIRecordMapper(source_url=cand.url, is_verified_api=True)
            for item in pag_result.records:
                if isinstance(item, dict):
                    mapped = mapper.map_record(item)
                    if mapped:
                        self.api_records.append(mapped)

        self.observability["api_record_count"] = len(self.api_records)
        return len(verified_candidates) > 0

    # -------------------------------------------------------------------------
    # Phase 3: Strategy Arbitration & Interactive Browser Exploration
    # -------------------------------------------------------------------------
    def _run_phase_3(self, result: ScrapeResult, decision: ArbitrationDecision) -> None:
        """
        Executes Phase 3 browser exploration adhering strictly to M4.1 & M4.2 isolation:
        - Authenticated EgressProxyServer on ephemeral port.
        - Chromium security args and websocket restrictions.
        - AdaptiveCDPInterceptor for pre-dispatch request/asset budget enforcement.
        - In-memory API payload capture without duplicate HTTP requests.
        """
        result.browser_used = True
        result.fallback_reason = self.observability["browser_escalation_reason"]

        if self.browser_client is not None:
            # Use provided browser client (e.g. for mocked tests or explicit client injection)
            import sys
            universal_scraper_mod = sys.modules.get("app.agents.universal_scraper")
            if universal_scraper_mod and hasattr(universal_scraper_mod, "_execute_browser_strategy"):
                profile_to_use = getattr(self, "profile", None)
                initial_reqs = result.requests_made
                universal_scraper_mod._execute_browser_strategy(
                    result.final_url or self.original_url,
                    profile_to_use,
                    result,
                    self.raw_budget,
                    self.browser_client,
                )
                added_reqs = max(0, result.requests_made - initial_reqs)
                for _ in range(added_reqs):
                    self.dual_budget.record_data_request()

                for r in result.records:
                    self.browser_records.append(legacy_to_adaptive(r, result.final_url or self.original_url, EvidenceTier.TIER_3_CONTAINER_DOM))
                self.observability["browser_record_count"] = len(self.browser_records)
                return

        proxy_server = None
        playwright = None
        browser = None
        context = None
        interceptor = None

        try:
            from playwright.sync_api import sync_playwright

            # 1. Start M4.1 Egress Proxy Server
            proxy_server = EgressProxyServer()
            proxy_server.start()

            # 2. Launch Playwright Chromium
            playwright = sync_playwright().start()
            security_args = get_chromium_security_args(proxy_server)
            proxy_cfg = get_playwright_proxy_config(proxy_server)

            browser = playwright.chromium.launch(
                headless=True,
                args=security_args,
                proxy=proxy_cfg,
            )

            context = browser.new_context(
                user_agent=DEFAULT_BROWSER_USER_AGENT,
                ignore_https_errors=True,
            )
            configure_browser_context(context)
            setup_websocket_restrictions(context)

            page = context.new_page()

            # 3. Attach AdaptiveCDPInterceptor
            def on_in_memory_api(endpoint_url: str, payload: Any):
                """Req 7: Maps browser-observed API payloads in memory without re-fetching."""
                mapper = APIRecordMapper(source_url=endpoint_url, is_verified_api=True)
                raw_items = find_record_collection(payload)
                for raw in raw_items:
                    if isinstance(raw, dict):
                        m_rec = mapper.map_record(raw)
                        if m_rec:
                            self.api_records.append(m_rec)

            interceptor = AdaptiveCDPInterceptor(
                budget=self.dual_budget,
                proxy_server=proxy_server,
                on_api_payload=on_in_memory_api,
                allow_localhost_for_tests=True,
            )
            interceptor.attach(page)

            # Navigate to target
            page.goto(result.final_url or self.original_url, wait_until="domcontentloaded", timeout=15000)

            # 4. Interactive exploration based on decision
            if decision == ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED:
                modal_ctrl = ModalDetailController(
                    config=InteractiveConfig(),
                    base_url=page.url,
                )
                modal_data = modal_ctrl.explore_modals(page)
                for title, info in modal_data.items():
                    assocs = info.get("associations", [])
                    if assocs:
                        for assoc in assocs:
                            rec = ExhibitorRecord(
                                company_name=assoc.company_name,
                                detail_url=assoc.detail_url,
                                website=assoc.website_url,
                                source_url=page.url,
                            )
                            self.browser_records.append(legacy_to_adaptive(rec, page.url, EvidenceTier.TIER_3_CONTAINER_DOM))
                    else:
                        rec = ExhibitorRecord(
                            company_name=title,
                            description=info.get("text", "")[:500] if info.get("text") else None,
                            source_url=page.url,
                        )
                        self.browser_records.append(legacy_to_adaptive(rec, page.url, EvidenceTier.TIER_3_CONTAINER_DOM))
                self.observability["browser_interaction_counts"]["modals_inspected"] = len(modal_data)

            else:
                # BROWSER_ENUMERATION_REQUIRED
                explorer = InteractiveDOMExplorer(
                    budget=self.dual_budget,
                    base_url=page.url,
                )
                exp_result = explorer.explore_directory(page)
                
                # Extract records from hydrated DOM using full DOM extractor
                hydrated_html = exp_result.final_dom_html or page.content()
                self.hydrated_html = hydrated_html
                dom_recs = extract_html_records(hydrated_html, page.url)
                if dom_recs:
                    for r in dom_recs:
                        self.browser_records.append(legacy_to_adaptive(r, page.url, EvidenceTier.TIER_3_CONTAINER_DOM))
                elif exp_result.associations:
                    for assoc in exp_result.associations:
                        rec = ExhibitorRecord(
                            company_name=assoc.company_name,
                            detail_url=assoc.detail_url,
                            website=assoc.website_url,
                            source_url=page.url,
                        )
                        self.browser_records.append(legacy_to_adaptive(rec, page.url, EvidenceTier.TIER_3_CONTAINER_DOM))

                self.observability["browser_interaction_counts"]["scrolls"] = getattr(exp_result, "scroll_iterations", 0)
                self.observability["browser_interaction_counts"]["load_more_clicks"] = getattr(exp_result, "load_more_clicks", 0)
                self.observability["browser_interaction_counts"]["show_more_clicks"] = 0
                self.observability["browser_interaction_counts"]["modals_inspected"] = getattr(exp_result, "modals_opened", 0)

            self.observability["browser_record_count"] = len(self.browser_records)

        except Exception as exc:
            logger.warning("Browser exploration encountered error: %s", exc)
            self.observability["errors"].append(f"BrowserExplorationError:{exc}")
            # Partial results preserved: earlier static & API records remain intact

        finally:
            # Clean up all browser resources in reverse order
            if interceptor:
                try:
                    interceptor.detach()
                except Exception:
                    pass
            if context:
                try:
                    context.close()
                except Exception:
                    pass
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            if playwright:
                try:
                    playwright.stop()
                except Exception:
                    pass
            if proxy_server:
                try:
                    proxy_server.shutdown()
                except Exception:
                    pass

    # -------------------------------------------------------------------------
    # Phase 4: Multi-Source Reconciliation & Quality Assessment
    # -------------------------------------------------------------------------
    def _run_phase_4(
        self,
        result: ScrapeResult,
        profile: Any,
        expected_total: Optional[int],
    ) -> None:
        """Merges all record streams using M3 ReconciliationEngine with strict tier precedence."""
        if self.browser_client is not None and (result.records or result.errors):
            # Preserves mocked legacy browser client results directly
            if result.records:
                result.success = True
                if not result.strategy:
                    result.strategy = "BROWSER_HTML"
            quality = evaluate_extraction_quality(
                records=result.records,
                duplicates_removed=result.duplicates_removed,
                pages_scraped=result.pages_scraped,
                expected_pages=None,
                expected_records=expected_total,
                budget_limited=getattr(self, "budget_limited", False) or self.dual_budget.is_exhausted()[0],
            )
            result.quality = quality
            result.quality_status = quality.quality_status.value
            result.quality_score = quality.quality_score
            return

        engine = ReconciliationEngine()

        # Primary sources: API records (Tier 1)
        # Secondary sources: Browser & Static DOM records (Tier 3)
        primary = list(self.api_records)
        secondary = list(self.browser_records) + list(self.static_records)

        reconciled_groups = engine.reconcile_sources(
            primary_records=primary,
            secondary_records=secondary,
        )

        final_adaptive = [group.record for group in reconciled_groups]
        self.final_reconciled_records = final_adaptive

        # Convert to legacy ExhibitorRecord conforming to 19-field contract
        legacy_records = [rec.to_legacy_record() for rec in final_adaptive]

        # Deduplicate with stats
        deduped_records, dups_removed = deduplicate_with_stats(legacy_records)
        result.records = deduped_records
        result.duplicates_removed = dups_removed

        # Associate detail URLs if missing
        html_for_details = getattr(self, "hydrated_html", None) or (profile.initial_content if profile else "")
        if html_for_details and result.records:
            associate_detail_urls(result.records, html_for_details, result.final_url or self.original_url)

        # Bounded Detail Enrichment
        should_enrich = getattr(self.raw_budget, "enrich_details", True)
        if should_enrich and result.records:
            rem_reqs = max(0, self.dual_budget.data_track.max_data_requests - self.dual_budget.current_data_requests)
            if rem_reqs > 0:
                result.records, detail_reqs = enrich_records(
                    result.records,
                    budget=self.raw_budget if isinstance(self.raw_budget, ScrapeBudget) else ScrapeBudget(
                        max_requests=self.dual_budget.data_track.max_data_requests,
                        timeout_seconds=getattr(self.dual_budget, "timeout_seconds", 15.0),
                    ),
                    current_requests=self.dual_budget.current_data_requests,
                    max_enrich=getattr(self.raw_budget, "max_detail_requests", None) if hasattr(self.raw_budget, "max_detail_requests") else None,
                )
                for _ in range(detail_reqs):
                    self.dual_budget.record_data_request()

                # Re-deduplicate in case enrichment merged records
                result.records, extra_dups = deduplicate_with_stats(result.records)
                result.duplicates_removed += extra_dups

        # Clean common footer contacts
        html_for_cleanup = getattr(self, "hydrated_html", None) or (profile.initial_content if profile else "")
        cleaned_records = clean_global_organizer_contacts(
            result.records,
            source_html=html_for_cleanup,
            source_url=result.final_url or self.original_url,
        )

        # Unified final normalization and validation partitioning
        valid_records = []
        rejected_records = []
        for r in cleaned_records:
            norm_r = normalize_record(r)
            is_valid, issues = validate_record(norm_r)
            if is_valid:
                valid_records.append(norm_r)
            else:
                rejected_records.append({
                    "company_name": norm_r.company_name,
                    "raw_record": norm_r.model_dump(),
                    "rejection_reasons": issues,
                })

        # Deduplicate valid records
        deduped_records, dups_removed = deduplicate_with_stats(valid_records)
        result.records = deduped_records
        result.duplicates_removed += dups_removed
        result.rejected_records = rejected_records

        # Quality evaluation
        quality = evaluate_extraction_quality(
            records=result.records,
            duplicates_removed=result.duplicates_removed,
            pages_scraped=result.pages_scraped,
            expected_pages=None,
            expected_records=expected_total,
            budget_limited=getattr(self, "budget_limited", False) or self.dual_budget.is_exhausted()[0],
        )
        result.quality = quality
        result.quality_status = quality.quality_status.value
        result.quality_score = quality.quality_score

        # Set final strategy
        if getattr(self, "static_strategy", None) == "IFRAME":
            result.strategy = "IFRAME"
        elif getattr(self, "static_strategy", None) == "DETAIL_PAGE":
            result.strategy = "DETAIL_PAGE"
        elif self.observability["browser_record_count"] > 0 or result.browser_used:
            result.strategy = "BROWSER"
        elif self.observability["api_record_count"] > 0:
            result.strategy = "API"
        else:
            result.strategy = getattr(self, "static_strategy", "HTML")

        result.success = len(result.records) > 0

        # Update final observability metrics
        self.observability["reconciled_record_count"] = len(result.records)
        if expected_total and expected_total > 0:
            self.observability["enumeration_coverage"] = round(len(result.records) / expected_total, 4)
        self.observability["field_completeness"] = self.arbiter.calculate_field_completeness(result.records)
