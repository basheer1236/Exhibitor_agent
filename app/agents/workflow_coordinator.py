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
from app.models.extraction_quality import QualityStatus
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
    provenance_context: Optional[Any] = None,
) -> AdaptiveExhibitorRecord:
    """Converts a legacy ExhibitorRecord to AdaptiveExhibitorRecord with provenance."""
    from app.core.contracts import CandidateProvenance

    if provenance_context is None:
        provenance_context = CandidateProvenance(
            source_url=source_url,
            extraction_method=tier.value,
            is_verified_api=(tier == EvidenceTier.TIER_1_VERIFIED_API),
        )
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
        provenance_context=provenance_context,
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
        job_id: Optional[str] = None,
    ):
        self.original_url = url
        self.dual_budget = normalize_budget(budget)
        self.raw_budget = budget or ScrapeBudget()
        self.arbiter = StrategyArbiter(arbiter_config)
        self.browser_client = browser_client
        self.job_id = job_id or "default"
        self.budget_limited: bool = False
        self.api_expected_total: Optional[int] = None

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

        from app.core.diagnostics import (
            StageDiagnosticCollector,
            ExecutionStatus,
            FailureCategory,
        )
        from app.extraction.feedback import evaluate_batch_feedback

        diag_collector = StageDiagnosticCollector(
            job_id=str(getattr(result, "job_id", "") or "job-adaptive"),
            source_url=self.original_url,
        )

        try:
            # -------------------------------------------------------------
            # Phase 1: Deterministic Static Extraction
            # -------------------------------------------------------------
            diag_collector.start_stage("PHASE_1_STATIC")
            p1_start = time.monotonic()
            self.observability["phases_executed"].append("PHASE_1_STATIC")
            from app.core.progress import progress_tracker
            progress_tracker.update(
                phase="DISCOVERY",
                message=f"Analyzing directory structure and pagination signals...",
                percent=10,
                log_entry=f"Starting analysis for: {self.original_url}",
                job_id=self.job_id,
            )
            profile, static_legacy_records, has_dynamic, has_modal, exp_total = self._run_phase_1(result)
            self.observability["phase_durations"]["PHASE_1_STATIC"] = round(time.monotonic() - p1_start, 4)

            access_ver = getattr(profile, "access_verification", None) if profile else None
            if isinstance(access_ver, dict):
                self.observability["access_verification"] = access_ver
                if not access_ver.get("is_accessible", True):
                    msg = access_ver.get("user_message") or "Automated access challenge or restriction detected."
                    diag_collector.record_stage(
                        stage_name="PHASE_1_STATIC",
                        status=ExecutionStatus.BLOCKED,
                        failure_category=FailureCategory.ACCESS_RESTRICTED,
                        retry_eligible=bool(access_ver.get("retry_eligible", False)),
                        extracted_count=0,
                        user_message=msg,
                        evidence=access_ver,
                    )
                    result.records = []
                    result.success = False
                    result.fallback_reason = msg
                    result.quality_status = QualityStatus.FAILED.value
                    self.observability["completeness_verification"] = "FAILED"
                    self.observability["completeness_reason"] = msg
                    self.observability["stopping_reason"] = FailureCategory.ACCESS_RESTRICTED.value
                    return result

            page_ver = getattr(profile, "page_verification", None) if profile else None
            if isinstance(page_ver, dict):
                self.observability["page_verification"] = page_ver
                pv_status = page_ver.get("status")
                if pv_status == "NON_DIRECTORY_PAGE":
                    msg = "This page does not appear to contain an exhibitor directory. Please submit the exhibitor listing page."
                    diag_collector.record_stage(
                        stage_name="PHASE_1_STATIC",
                        status=ExecutionStatus.FAILED,
                        failure_category=FailureCategory.NO_EXHIBITOR_DIRECTORY_DETECTED,
                        extracted_count=0,
                        user_message=msg,
                        evidence=page_ver,
                    )
                    result.records = []
                    result.success = False
                    result.fallback_reason = msg
                    result.quality_status = QualityStatus.FAILED.value
                    self.observability["completeness_verification"] = "NONE"
                    self.observability["completeness_reason"] = msg
                    self.observability["stopping_reason"] = "NON_DIRECTORY_PAGE"
                    return result
                if pv_status == "EMPTY_DIRECTORY" and len(static_legacy_records) == 0:
                    msg = "The page was accessible, but we could not identify any exhibitor records."
                    diag_collector.record_stage(
                        stage_name="PHASE_1_STATIC",
                        status=ExecutionStatus.FAILED,
                        failure_category=FailureCategory.NO_EXHIBITOR_DIRECTORY_DETECTED,
                        extracted_count=0,
                        user_message=msg,
                        evidence=page_ver,
                    )
                    result.records = []
                    result.success = False
                    result.fallback_reason = msg
                    result.quality_status = QualityStatus.FAILED.value
                    self.observability["completeness_verification"] = "NONE"
                    self.observability["completeness_reason"] = msg
                    self.observability["stopping_reason"] = "EMPTY_DIRECTORY"
                    return result

            diag_collector.record_stage(
                stage_name="PHASE_1_STATIC",
                status=ExecutionStatus.SUCCESS if len(static_legacy_records) > 0 else (
                    ExecutionStatus.PARTIAL_SUCCESS if has_dynamic else ExecutionStatus.SKIPPED
                ),
                extracted_count=len(static_legacy_records),
                user_message=f"Static analysis discovered {len(static_legacy_records)} candidate records.",
                evidence={"has_dynamic": has_dynamic, "has_modal": has_modal, "expected_total": exp_total},
            )

            # -------------------------------------------------------------
            # Phase 2: Adaptive API Discovery & Pagination
            # -------------------------------------------------------------
            diag_collector.start_stage("PHASE_2_API")
            p2_start = time.monotonic()
            self.observability["phases_executed"].append("PHASE_2_API")
            api_candidates_found = self._run_phase_2(profile, result)
            self.observability["phase_durations"]["PHASE_2_API"] = round(time.monotonic() - p2_start, 4)
            diag_collector.record_stage(
                stage_name="PHASE_2_API",
                status=ExecutionStatus.SUCCESS if len(self.api_records) > 0 else (
                    ExecutionStatus.SKIPPED if not api_candidates_found else ExecutionStatus.PARTIAL_SUCCESS
                ),
                extracted_count=len(self.api_records),
                user_message=f"API discovery yielded {len(self.api_records)} structured records.",
            )

            # -------------------------------------------------------------
            # Phase 3: Strategy Arbitration & Interactive Browser Exploration
            # -------------------------------------------------------------
            diag_collector.start_stage("PHASE_3_BROWSER")
            p3_start = time.monotonic()
            all_collected_records = self.api_records + self.static_records
            all_raw = [r.to_legacy_record() for r in all_collected_records]

            # Unpack DualTrackBudget.is_exhausted() properly: (is_exhausted, reason)
            budget_exhausted, budget_reason = self.dual_budget.is_exhausted()

            remaining_reqs = max(0, self.dual_budget.data_track.max_data_requests - self.dual_budget.current_data_requests)
            remaining_bytes = max(0, self.dual_budget.asset_track.max_asset_bytes - self.dual_budget.current_asset_bytes)

            feedback_analysis = None
            if self.static_strategy == "DETAIL_PAGE":
                decision = ArbitrationDecision.RECONCILIATION_READY
                reason = "Single exhibitor detail page already extracted."
            else:
                feedback_analysis = evaluate_batch_feedback(
                    candidates=all_raw,
                    has_dynamic_evidence=has_dynamic,
                    has_modal_evidence=has_modal,
                    has_browser_executed=False,
                    expected_total=exp_total,
                )
                self.observability["feedback_analysis"] = feedback_analysis.to_dict()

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
                    feedback_analysis=feedback_analysis,
                )

            self.observability["strategies_selected"].append(decision.value)
            self.observability["browser_escalation_reason"] = reason

            if decision in {
                ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED,
                ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED,
            }:
                self.observability["phases_executed"].append("PHASE_3_BROWSER")
                self._run_phase_3(result, decision)
                diag_collector.record_stage(
                    stage_name="PHASE_3_BROWSER",
                    status=ExecutionStatus.SUCCESS if len(self.browser_records) > 0 else ExecutionStatus.PARTIAL_SUCCESS,
                    extracted_count=len(self.browser_records),
                    user_message=f"Browser exploration escalated ({reason}) and yielded {len(self.browser_records)} records.",
                )
            else:
                self.observability["skipped_strategies"].append(
                    f"BROWSER_SKIPPED:{decision.value}"
                )
                diag_collector.record_stage(
                    stage_name="PHASE_3_BROWSER",
                    status=ExecutionStatus.SKIPPED,
                    user_message=f"Browser exploration skipped: {reason}",
                )

            self.observability["phase_durations"]["PHASE_3_BROWSER"] = round(time.monotonic() - p3_start, 4)

            # -------------------------------------------------------------
            # Phase 4: Multi-Source Reconciliation & Quality Assessment
            # -------------------------------------------------------------
            diag_collector.start_stage("PHASE_4_RECONCILIATION")
            p4_start = time.monotonic()
            self.observability["phases_executed"].append("PHASE_4_RECONCILIATION")
            self._run_phase_4(result, profile, getattr(self, "api_expected_total", None) or exp_total)
            self.observability["phase_durations"]["PHASE_4_RECONCILIATION"] = round(time.monotonic() - p4_start, 4)
            if len(result.records) > 0:
                acct = self.observability.get("phase4_accounting", {})
                verified_cnt = int(acct.get("verified_exhibitors", 0))
                likely_cnt = int(acct.get("likely_exhibitors", 0))
                diag_collector.record_stage(
                    stage_name="PHASE_4_RECONCILIATION",
                    status=ExecutionStatus.SUCCESS,
                    extracted_count=len(result.records),
                    verified_count=verified_cnt,
                    user_message=(
                        f"Reconciliation produced {len(result.records)} KEEP records "
                        f"({verified_cnt} verified, {likely_cnt} likely)."
                    ),
                    evidence=acct,
                )
            else:
                review_recs = self.observability.get("review_records") or []
                rejected_recs = getattr(result, "rejected_records", None) or []
                if review_recs:
                    failure_cat = FailureCategory.CLASSIFICATION_UNCERTAINTY
                    failure_msg = (
                        "We found potential exhibitor records, but could not confidently verify them. "
                        "These records require manual review."
                    )
                elif rejected_recs:
                    failure_cat = FailureCategory.ALL_CANDIDATES_REJECTED
                    failure_msg = (
                        "All extracted elements were unverified image logos or non-exhibitor items without directory structure."
                    )
                else:
                    failure_cat = FailureCategory.NO_EXHIBITOR_DIRECTORY_DETECTED
                    failure_msg = "No exhibitor records found in page directory."

                diag_collector.record_stage(
                    stage_name="PHASE_4_RECONCILIATION",
                    status=ExecutionStatus.FAILED,
                    failure_category=failure_cat,
                    extracted_count=len(review_recs),
                    user_message=failure_msg,
                )
                result.fallback_reason = failure_msg

        except Exception as exc:
            logger.error("WorkflowCoordinator execution error: %s", exc, exc_info=True)
            result.errors.append(str(exc))
            self.observability["errors"].append(str(exc))
            result.success = False

            # Map exception to appropriate failure category and record in diag_collector
            from app.discovery.http import HTTPStatusError, HTTPTimeoutError
            from app.discovery.page_verifier import classify_http_status_error
            from app.guardrails.url import DNSResolutionError, InvalidURLError, SecurityError

            stage_status = ExecutionStatus.FAILED
            retry_eligible = False
            exc_status_code = getattr(exc, "status_code", None)
            access_res = classify_http_status_error(exc_status_code, str(exc)) if isinstance(exc, HTTPStatusError) else None

            if access_res is not None:
                cat = access_res.failure_category or FailureCategory.ACCESS_RESTRICTED
                user_msg = access_res.user_message
                stage_status = ExecutionStatus.BLOCKED
                retry_eligible = access_res.retry_eligible
                self.observability["access_verification"] = access_res.to_dict()
            elif isinstance(exc, DNSResolutionError):
                cat = FailureCategory.DNS_OR_CONNECTION_FAILURE
                user_msg = "We could not locate this website. Please check the URL."
            elif isinstance(exc, (InvalidURLError, SecurityError)):
                cat = FailureCategory.URL_VALIDATION_FAILURE
                user_msg = "The URL entered is invalid. Please provide a valid exhibitor directory URL."
            elif isinstance(exc, HTTPTimeoutError):
                cat = FailureCategory.HTTP_FAILURE
                user_msg = "The website took too long to respond."
            else:
                exc_str = str(exc).lower()
                if "dns" in exc_str or "getaddrinfo" in exc_str or "resolution failed" in exc_str or "name or service not known" in exc_str:
                    cat = FailureCategory.DNS_OR_CONNECTION_FAILURE
                    user_msg = "We could not locate this website. Please check the URL."
                elif "timeout" in exc_str or "timed out" in exc_str:
                    cat = FailureCategory.HTTP_FAILURE
                    user_msg = "The website took too long to respond."
                elif "connection" in exc_str or "ssl" in exc_str or "cert" in exc_str or "refused" in exc_str or "unreachable" in exc_str or "status" in exc_str or "http" in exc_str:
                    cat = FailureCategory.DNS_OR_CONNECTION_FAILURE
                    user_msg = "We could not connect to this website. Please try again later."
                else:
                    cat = FailureCategory.CANDIDATE_EXTRACTION_FAILURE
                    user_msg = "Something went wrong while processing this directory. Please try again later."

            current_stages = list(diag_collector._stage_starts.keys())
            active_stage_name = current_stages[-1] if current_stages else "PIPELINE_EXECUTION"
            diag_collector.record_stage(
                stage_name=active_stage_name,
                status=stage_status,
                failure_category=cat,
                retry_eligible=retry_eligible,
                technical_details=str(exc),
                user_message=user_msg,
            )
            result.fallback_reason = user_msg

            # Emergency fallback: route any collected candidates through Phase 4 classification & quarantine
            if not result.records and (self.api_records or self.browser_records or self.static_records):
                try:
                    self._run_phase_4(
                        result,
                        getattr(self, "profile", None),
                        getattr(self, "api_expected_total", None),
                    )
                    if result.records:
                        result.success = True
                        if result.quality is not None:
                            result.quality_status = "PARTIAL"
                except Exception as salvage_exc:
                    logger.error("Emergency Phase 4 salvage failed: %s", salvage_exc, exc_info=True)
                    result.records = []
                    result.success = False
                    raw_pool = self.api_records + self.browser_records + self.static_records
                    self.observability["salvage_candidates_unclassified"] = [
                        {
                            "company_name": str(r.company_name.value or ""),
                            "candidate_id": r.provenance_context.candidate_id if r.provenance_context else None,
                        }
                        for r in raw_pool[:100]
                    ]
                    result.errors.append(f"Phase 4 salvage failed: {salvage_exc}")

        finally:
            finished_at = datetime.now(timezone.utc)
            result.finished_at = finished_at
            result.duration_seconds = round((finished_at - started_at).total_seconds(), 4)
            result.requests_made = self.dual_budget.current_data_requests
            self.observability["data_requests_consumed"] = self.dual_budget.current_data_requests
            self.observability["assets_consumed"] = self.dual_budget.current_asset_count
            self.observability["stage_diagnostics"] = diag_collector.get_summary()

            if not result.records:
                result.success = False
                if not result.fallback_reason:
                    summary = self.observability["stage_diagnostics"]
                    result.fallback_reason = summary.get("primary_user_message")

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

        # Detect dynamic SPA evidence (including JS click-pagination when expected_total > static records)
        lower_html = initial_html.lower()
        has_pagination_ui = any(
            tok in lower_html
            for tok in ("pagination", 'aria-label="next"', "aria-label='next'", "page-item", "page-link")
        )
        has_dynamic = should_use_browser(profile, result) or bool(
            "/_next/" in lower_html
            or "/static/chunks/" in lower_html
            or 'id="__next"' in lower_html
            or "data-reactroot" in lower_html
            or "ng-version" in lower_html
            or '<app-root' in lower_html
            or 'v-cloak' in lower_html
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
            is_swapcard_single = False
            if universal_scraper_mod and hasattr(universal_scraper_mod, "_extract_swapcard_single_exhibitor"):
                single_rec = universal_scraper_mod._extract_swapcard_single_exhibitor(initial_html, self.original_url)
                if single_rec:
                    is_swapcard_single = True
            if not single_rec and universal_scraper_mod and hasattr(universal_scraper_mod, "_extract_generic_single_exhibitor"):
                single_rec = universal_scraper_mod._extract_generic_single_exhibitor(
                    initial_html,
                    self.original_url,
                    browser_client=self.browser_client,
                    budget=self.raw_budget,
                )
            if single_rec:
                self.static_strategy = "DETAIL_PAGE"
                tier = EvidenceTier.TIER_1_VERIFIED_API if is_swapcard_single else EvidenceTier.TIER_3_CONTAINER_DOM
                self.static_records.append(legacy_to_adaptive(single_rec, self.original_url, tier))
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
                                    from app.extraction.html_records import extract_html_records_with_context
                                    curr_page = page_dict.get("page") or (result.pages_scraped + 1)
                                    page_recs, page_provs = extract_html_records_with_context(
                                        page_dict["content"], page_dict["url"],
                                        extraction_method_prefix="HTML", pagination_page=curr_page,
                                    )
                                    if not page_recs:
                                        break
                                    if page_dict.get("content"):
                                        associate_detail_urls(page_recs, page_dict["content"], page_dict["url"])
                                    self.dual_budget.record_data_request()
                                    result.pages_scraped += 1
                                    for idx, r in enumerate(page_recs):
                                        prov = page_provs[idx] if idx < len(page_provs) else None
                                        self.static_records.append(legacy_to_adaptive(r, page_dict["url"], EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=prov))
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
            from app.extraction.html_records import extract_html_records_with_context
            raw_html_records, raw_html_provs = extract_html_records_with_context(
                initial_html, profile.url, extraction_method_prefix="HTML", pagination_page=1,
            )
            if raw_html_records:
                if initial_html:
                    associate_detail_urls(raw_html_records, initial_html, profile.url)
                for idx, r in enumerate(raw_html_records):
                    prov = raw_html_provs[idx] if idx < len(raw_html_provs) else None
                    self.static_records.append(legacy_to_adaptive(r, profile.url, EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=prov))
                result.pages_scraped = 1
                from app.core.progress import progress_tracker
                progress_tracker.update(
                    phase="EXTRACTION",
                    message=f"Page 1: Found {len(raw_html_records)} exhibitors",
                    percent=20,
                    pages_scraped=1,
                    records_found=len(self.static_records),
                    log_entry=f"Page 1: Extracted {len(raw_html_records)} exhibitors",
                    job_id=self.job_id,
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
                    if total_pages is not None and signal.get("type") != "link_parameter":
                        fetch_kwargs["total_pages"] = total_pages
                    if step > 1:
                        fetch_kwargs["step"] = step
                    if signal.get("additional_query_params"):
                        fetch_kwargs["additional_query_params"] = signal["additional_query_params"]
                    if signal.get("next_url"):
                        fetch_kwargs["next_url"] = signal["next_url"]
                    if signal.get("letters"):
                        fetch_kwargs["letters"] = signal["letters"]

                    for page_dict in fetch_pages(
                        profile.url,
                        parameter,
                        start_page=2,
                        budget=self.raw_budget,
                        **fetch_kwargs,
                    ):
                        from app.extraction.html_records import extract_html_records_with_context
                        curr_page = page_dict.get("page") or (result.pages_scraped + 1)
                        page_recs, page_provs = extract_html_records_with_context(
                            page_dict["content"], page_dict["url"],
                            extraction_method_prefix="HTML", pagination_page=curr_page,
                        )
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
                        prov_by_obj = {id(rec): prov for rec, prov in zip(page_recs, page_provs)}
                        for r in new_recs[:remaining]:
                            prov = prov_by_obj.get(id(r))
                            self.static_records.append(legacy_to_adaptive(r, page_dict["url"], EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=prov))

                        from app.core.progress import progress_tracker
                        progress_tracker.update(
                            phase="PAGINATION",
                            message=f"Scraped page {result.pages_scraped} ({len(self.static_records)} exhibitors found)",
                            percent=20 + min(35, result.pages_scraped * 3),
                            pages_scraped=result.pages_scraped,
                            records_found=len(self.static_records),
                            log_entry=f"Page {result.pages_scraped}: +{len(new_recs)} exhibitors (Total: {len(self.static_records)})",
                            job_id=self.job_id,
                        )

                        if len(self.static_records) >= self.dual_budget.max_records:
                            if total_pages is None or result.pages_scraped < total_pages:
                                self.budget_limited = True
                            break
                        if result.pages_scraped >= getattr(self.raw_budget, "max_pages", 10):
                            self.budget_limited = True
                            break

        self.observability["static_record_count"] = len(self.static_records)
        if not has_dynamic and has_pagination_ui and expected_total and expected_total > len(self.static_records):
            has_dynamic = True
        return profile, raw_html_records, has_dynamic, has_modal, expected_total

    def _detect_expected_total(self, html: str) -> Optional[int]:
        """Detects expected exhibitor total from count strings in HTML."""
        if not html:
            return None
        plain_text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
        patterns = [
            r'["\']?found_posts["\']?\s*:\s*(\d+)',
            r'(?:showing|found|total)\s+(?:\d+\s*(?:[-–]|to)\s*\d+\s+of\s+)?(\d+)\s*(?:exhibitors|companies|results|items|participants)',
            r'(\d+)\s+(?:exhibitors|companies|participants)\s+(?:found|available)',
            r'total_count["\']?\s*:\s*(\d+)',
        ]
        for target in (html, plain_text):
            for pat in patterns:
                m = re.search(pat, target, re.IGNORECASE)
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
                    from app.core.contracts import CandidateProvenance
                    result.pages_scraped = 1
                    for r in records:
                        api_prov = CandidateProvenance(
                            source_url=profile.url,
                            extraction_method="API",
                            api_endpoint=profile.url,
                            is_verified_api=True,
                            pagination_page=1,
                        )
                        self.api_records.append(legacy_to_adaptive(r, profile.url, EvidenceTier.TIER_1_VERIFIED_API, provenance_context=api_prov))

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
                            curr_page = page_dict.get("page_number") or page_dict.get("page") or (result.pages_scraped + 1)
                            from app.core.contracts import CandidateProvenance
                            for pr in new_recs[:remaining]:
                                api_prov = CandidateProvenance(
                                    source_url=profile.url,
                                    extraction_method="API",
                                    api_endpoint=page_dict.get("url") or profile.url,
                                    is_verified_api=True,
                                    pagination_page=curr_page,
                                )
                                self.api_records.append(legacy_to_adaptive(pr, profile.url, EvidenceTier.TIER_1_VERIFIED_API, provenance_context=api_prov))
                            result.pages_scraped += 1
                            if len(self.api_records) >= self.dual_budget.max_records:
                                if raw_total is None or result.pages_scraped < raw_total:
                                    self.budget_limited = True
                                break
                            if result.pages_scraped >= total_pages:
                                if raw_total and raw_total > total_pages:
                                    self.budget_limited = True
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
                        from app.core.contracts import CandidateProvenance
                        for r in records:
                            api_prov = CandidateProvenance(
                                source_url=endpoint,
                                extraction_method="API",
                                api_endpoint=endpoint,
                                is_verified_api=True,
                                pagination_page=1,
                            )
                            self.api_records.append(legacy_to_adaptive(r, endpoint, EvidenceTier.TIER_1_VERIFIED_API, provenance_context=api_prov))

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
                                curr_page = page_dict.get("page_number") or page_dict.get("page") or (result.pages_scraped + 1)
                                from app.core.contracts import CandidateProvenance
                                for pr in new_recs[:remaining]:
                                    api_prov = CandidateProvenance(
                                        source_url=endpoint,
                                        extraction_method="API",
                                        api_endpoint=page_dict.get("url") or endpoint,
                                        is_verified_api=True,
                                        pagination_page=curr_page,
                                    )
                                    self.api_records.append(legacy_to_adaptive(pr, endpoint, EvidenceTier.TIER_1_VERIFIED_API, provenance_context=api_prov))
                                result.pages_scraped += 1
                                if len(self.api_records) >= self.dual_budget.max_records:
                                    if raw_total is None or result.pages_scraped < raw_total:
                                        self.budget_limited = True
                                    break
                                if result.pages_scraped >= total_pages:
                                    if raw_total and raw_total > total_pages:
                                        self.budget_limited = True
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

        from app.extraction.api_pagination_adaptive import AdaptivePaginationResult, PaginationStatus
        paginator = AdaptiveAPIPaginator(base_url=profile.url)
        for cand, v_res in verified_candidates:
            exhausted, _ = self.dual_budget.is_exhausted()
            if exhausted:
                self.budget_limited = True
                break

            init_records: list = []
            for _attr in ("initial_records", "records_sample", "sample_records"):
                _candidate_list = getattr(v_res, _attr, None)
                if isinstance(_candidate_list, list) and _candidate_list:
                    init_records = _candidate_list
                    break

            raw_payload = getattr(v_res, "initial_payload", None)
            if not isinstance(raw_payload, dict):
                raw_payload = getattr(v_res, "payload", None)
            init_payload = raw_payload if isinstance(raw_payload, dict) else None

            raw_style = getattr(v_res, "pagination_style", None)
            inferred_style = raw_style.upper() if isinstance(raw_style, str) else ""
            raw_col_key = getattr(v_res, "collection_key", None)
            collection_key = raw_col_key if isinstance(raw_col_key, str) and raw_col_key else None
            raw_total = getattr(v_res, "total_count", None)
            verified_total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
            cand_lower = cand.url.lower()
            style = PaginationStyle.PAGE_NUMBER

            if inferred_style == "NONE" and init_records:
                pag_result = AdaptivePaginationResult(
                    records=list(init_records),
                    pages_fetched=1,
                    requests_made=0,
                    status=PaginationStatus.COMPLETED_END_OF_COLLECTION,
                    termination_reason="END_OF_COLLECTION_REACHED",
                    expected_total=verified_total,
                )
            else:
                if inferred_style == "NEXT_LINK" or (init_payload and paginator._extract_next_link(init_payload, cand.url)):
                    style = PaginationStyle.NEXT_LINK
                elif inferred_style == "CURSOR" or (init_payload and paginator._extract_cursor_token(init_payload)) or any(
                    tok in cand_lower for tok in ("cursor=", "after=", "pagetoken=", "next_cursor=", "continuation=", "token=")
                ):
                    style = PaginationStyle.CURSOR
                elif inferred_style == "OFFSET" or any(tok in cand_lower for tok in ("offset=", "start=", "skip=")):
                    style = PaginationStyle.OFFSET

                pag_result = paginator.paginate(
                    endpoint_url=cand.url,
                    style=style,
                    budget=self.dual_budget,
                    collection_key=collection_key,
                    initial_records=init_records,
                    initial_payload=init_payload,
                )

            result.pages_scraped += pag_result.pages_fetched
            self.observability["api_pagination_style"] = style.value
            self.observability["api_pagination_status"] = pag_result.status.value
            self.observability["api_pagination_termination_reason"] = pag_result.termination_reason
            self.observability["stopping_reason"] = pag_result.termination_reason

            if pag_result.status in {
                PaginationStatus.HALTED_BUDGET_EXHAUSTED,
                PaginationStatus.HALTED_PAGE_LIMIT,
                PaginationStatus.HALTED_RATE_LIMITED,
                PaginationStatus.HALTED_LOOP_DETECTED,
            }:
                self.budget_limited = True
            elif pag_result.status == PaginationStatus.HALTED_TRANSPORT_ERROR:
                self.budget_limited = True
                result.errors.append(f"API pagination halted: {pag_result.termination_reason}")

            if getattr(pag_result, "expected_total", None) is not None:
                self.api_expected_total = pag_result.expected_total
            elif verified_total is not None and self.api_expected_total is None:
                self.api_expected_total = verified_total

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
                import inspect
                bs_kwargs: Dict[str, Any] = {}
                try:
                    if "job_id" in inspect.signature(universal_scraper_mod._execute_browser_strategy).parameters:
                        bs_kwargs["job_id"] = self.job_id
                except Exception:
                    pass
                universal_scraper_mod._execute_browser_strategy(
                    result.final_url or self.original_url,
                    profile_to_use,
                    result,
                    self.raw_budget,
                    self.browser_client,
                    **bs_kwargs,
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
        page = None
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
            _NON_EXHIBITOR_API_HOSTS_OR_PATHS = (
                "cookielaw.org",
                "onetrust.com",
                "cookiebot.com",
                "trustarc.com",
                "quantcast.com",
                "googletagmanager.com",
                "google-analytics.com",
                "doubleclick.net",
                "rum.hlx.page",
                "/consent/",
                "/cookie",
            )

            def on_in_memory_api(endpoint_url: str, payload: Any):
                """Req 7: Maps browser-observed API payloads in memory without blindly marking verified."""
                from app.discovery.api_verifier import (
                    CollectionVerifier,
                    is_ui_config_collection,
                    is_ui_config_item,
                )

                ep_lower = (endpoint_url or "").lower()
                if any(marker in ep_lower for marker in _NON_EXHIBITOR_API_HOSTS_OR_PATHS):
                    return

                self.observability["cdp_api_responses_captured"] = (
                    int(self.observability.get("cdp_api_responses_captured", 0)) + 1
                )

                config_filtered_in_collection = [0]
                raw_items = find_record_collection(payload, config_filtered_count=config_filtered_in_collection)
                dict_items = [item for item in raw_items if isinstance(item, dict)]

                if config_filtered_in_collection[0] > 0:
                    self.observability["api_config_records_filtered"] = (
                        int(self.observability.get("api_config_records_filtered", 0))
                        + config_filtered_in_collection[0]
                    )

                if not dict_items:
                    if config_filtered_in_collection[0] > 0:
                        self.observability["cdp_api_records_raw"] = (
                            int(self.observability.get("cdp_api_records_raw", 0))
                            + config_filtered_in_collection[0]
                        )
                    return

                self.observability["cdp_api_records_raw"] = (
                    int(self.observability.get("cdp_api_records_raw", 0))
                    + len(dict_items)
                    + config_filtered_in_collection[0]
                )

                if is_ui_config_collection(dict_items):
                    self.observability["api_config_records_filtered"] = (
                        int(self.observability.get("api_config_records_filtered", 0)) + len(dict_items)
                    )
                    return

                non_config_items = [item for item in dict_items if not is_ui_config_item(item)]
                filtered_out = len(dict_items) - len(non_config_items)
                if filtered_out > 0:
                    self.observability["api_config_records_filtered"] = (
                        int(self.observability.get("api_config_records_filtered", 0)) + filtered_out
                    )
                if not non_config_items:
                    return

                is_verified = bool(non_config_items) and CollectionVerifier()._is_valid_exhibitor_collection(non_config_items)
                mapper = APIRecordMapper(
                    source_url=endpoint_url,
                    is_verified_api=is_verified,
                    extraction_method="CDP_API",
                )
                mapped_count = 0
                for raw in non_config_items:
                    m_rec = mapper.map_record(raw)
                    if m_rec:
                        self.api_records.append(m_rec)
                        mapped_count += 1

                if is_verified:
                    self.observability["verified_api_record_count"] = (
                        int(self.observability.get("verified_api_record_count", 0)) + mapped_count
                    )
                else:
                    self.observability["unverified_api_record_count"] = (
                        int(self.observability.get("unverified_api_record_count", 0)) + mapped_count
                    )
                self.observability["api_record_count"] = len(self.api_records)

            interceptor = AdaptiveCDPInterceptor(
                budget=self.dual_budget,
                proxy_server=proxy_server,
                on_api_payload=on_in_memory_api,
                allow_localhost_for_tests=True,
            )
            interceptor.attach(page)

            # Navigate to target and allow SPA XHRs to settle before DOM/API inspection
            page.goto(result.final_url or self.original_url, wait_until="domcontentloaded", timeout=15000)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass

            # 4. Interactive exploration based on decision
            from app.core.contracts import CandidateProvenance
            if decision == ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED:
                modal_ctrl = ModalDetailController(
                    config=InteractiveConfig(),
                    base_url=page.url,
                )
                modal_data = modal_ctrl.explore_modals(page)
                for title, info in modal_data.items():
                    modal_txt = info.get("text", "")[:300] if info.get("text") else None
                    # Try to link parent candidate_id from static/browser records by normalized title
                    parent_cid = None
                    for existing in (self.static_records + self.browser_records):
                        if str(existing.company_name.value or "").strip().lower() == str(title).strip().lower():
                            if existing.provenance_context:
                                parent_cid = existing.provenance_context.candidate_id
                                break
                    assocs = info.get("associations", [])
                    if assocs:
                        for assoc in assocs:
                            rec = ExhibitorRecord(
                                company_name=assoc.company_name,
                                detail_url=assoc.detail_url,
                                website=assoc.website_url,
                                source_url=page.url,
                            )
                            m_prov = CandidateProvenance(
                                source_url=page.url,
                                extraction_method="MODAL",
                                modal_parent_candidate_id=parent_cid,
                                modal_context=modal_txt,
                                surrounding_text=modal_txt,
                            )
                            self.browser_records.append(legacy_to_adaptive(rec, page.url, EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=m_prov))
                    else:
                        rec = ExhibitorRecord(
                            company_name=title,
                            description=info.get("text", "")[:500] if info.get("text") else None,
                            source_url=page.url,
                        )
                        m_prov = CandidateProvenance(
                            source_url=page.url,
                            extraction_method="MODAL",
                            modal_parent_candidate_id=parent_cid,
                            modal_context=modal_txt,
                            surrounding_text=modal_txt,
                        )
                        self.browser_records.append(legacy_to_adaptive(rec, page.url, EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=m_prov))
                self.observability["browser_interaction_counts"]["modals_inspected"] = len(modal_data)
                modals_discovered = getattr(modal_ctrl, "last_triggers_found", len(modal_data))
                modal_capped = bool(getattr(modal_ctrl, "last_modal_limit_reached", False)) or (
                    modals_discovered > len(modal_data) and len(modal_data) >= modal_ctrl.config.max_modal_samples
                )
                self.observability["browser_interaction_counts"]["modals_discovered"] = modals_discovered
                self.observability["browser_interaction_counts"]["modal_limit_reached"] = modal_capped
                if modal_capped:
                    self.budget_limited = True
                    self.observability["stopping_reason"] = f"MODAL_SAMPLE_LIMIT_REACHED ({len(modal_data)}/{modals_discovered})"
                else:
                    self.observability["stopping_reason"] = "MODAL_EXPLORATION_COMPLETE"

            else:
                # BROWSER_ENUMERATION_REQUIRED
                explorer = InteractiveDOMExplorer(
                    budget=self.dual_budget,
                    base_url=page.url,
                )
                profile_has_modal = bool(getattr(getattr(self, "profile", None), "has_modal", False))
                exp_result = explorer.explore_directory(
                    page,
                    enable_modals=profile_has_modal,
                    extract_associations=False,
                    max_pagination_pages=getattr(self.raw_budget, "max_pages", 50),
                    job_id=self.job_id,
                )

                # Extract records from all visited page snapshots (if click pagination ran) or final hydrated DOM
                hydrated_html = exp_result.final_dom_html or page.content()
                self.hydrated_html = hydrated_html
                if self.observability.get("expected_total") is None and hydrated_html:
                    hydrated_total = self._detect_expected_total(hydrated_html)
                    if hydrated_total is not None:
                        self.observability["expected_total"] = hydrated_total
                        self.api_expected_total = self.api_expected_total or hydrated_total

                from app.extraction.html_records import extract_html_records_with_context
                snapshots = getattr(exp_result, "page_html_snapshots", None) or []
                if len(snapshots) > 1:
                    result.pages_scraped = max(result.pages_scraped, len(snapshots))
                    for page_idx, snap_html in enumerate(snapshots, start=1):
                        if len(self.browser_records) >= self.dual_budget.max_records:
                            self.budget_limited = True
                            break
                        dom_recs, dom_provs = extract_html_records_with_context(
                            snap_html,
                            page.url,
                            extraction_method_prefix="PLAYWRIGHT_DOM",
                            pagination_page=page_idx,
                        )
                        for idx, r in enumerate(dom_recs):
                            if len(self.browser_records) >= self.dual_budget.max_records:
                                self.budget_limited = True
                                break
                            prov = dom_provs[idx] if idx < len(dom_provs) else None
                            self.browser_records.append(legacy_to_adaptive(r, page.url, EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=prov))
                else:
                    dom_recs, dom_provs = extract_html_records_with_context(
                        hydrated_html, page.url, extraction_method_prefix="PLAYWRIGHT_DOM",
                    )
                    if dom_recs:
                        for idx, r in enumerate(dom_recs):
                            prov = dom_provs[idx] if idx < len(dom_provs) else None
                            self.browser_records.append(legacy_to_adaptive(r, page.url, EvidenceTier.TIER_3_CONTAINER_DOM, provenance_context=prov))
                    elif exp_result.associations:
                        for assoc in exp_result.associations:
                            rec = ExhibitorRecord(
                                company_name=assoc.company_name,
                                detail_url=assoc.detail_url,
                                website=assoc.website_url,
                                source_url=page.url,
                            )
                            self.browser_records.append(legacy_to_adaptive(rec, page.url, EvidenceTier.TIER_3_CONTAINER_DOM))

                scroll_limited = bool(getattr(exp_result, "scroll_limit_reached", False))
                lm_limited = bool(getattr(exp_result, "load_more_limit_reached", False))
                modal_limited = bool(getattr(exp_result, "modal_limit_reached", False))
                cp_limited = bool(getattr(exp_result, "click_pagination_limit_reached", False))
                stop_reason = str(getattr(exp_result, "stopping_reason", "") or "NATURAL_COMPLETION")

                self.observability["browser_interaction_counts"]["scrolls"] = getattr(exp_result, "scroll_iterations", 0)
                self.observability["browser_interaction_counts"]["load_more_clicks"] = getattr(exp_result, "load_more_clicks", 0)
                self.observability["browser_interaction_counts"]["pages_clicked"] = len(snapshots) if snapshots else 1
                self.observability["browser_interaction_counts"]["modals_inspected"] = getattr(exp_result, "modals_opened", 0)
                self.observability["browser_interaction_counts"]["modals_discovered"] = getattr(exp_result, "modals_discovered", 0)
                self.observability["browser_interaction_counts"]["scroll_limit_reached"] = scroll_limited
                self.observability["browser_interaction_counts"]["load_more_limit_reached"] = lm_limited
                self.observability["browser_interaction_counts"]["modal_limit_reached"] = modal_limited
                self.observability["browser_interaction_counts"]["click_pagination_limit_reached"] = cp_limited
                self.observability["stopping_reason"] = stop_reason
                if scroll_limited or lm_limited or modal_limited or cp_limited or "DEADLINE_REACHED" in stop_reason or "BUDGET_EXHAUSTED" in stop_reason:
                    self.budget_limited = True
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
            if page:
                try:
                    page.close()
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

        from app.quality.classifier import classify_exhibitor_candidate

        # ------------------------------------------------------------------
        # Step 1 (Phase 4): Classify EVERY original candidate independently
        # with its own CandidateProvenance BEFORE reconciliation/dedup!
        # ------------------------------------------------------------------
        rejected_records = []
        classification_audit = []
        provenance_merged_count = 0

        def _classify_and_filter(source_list: List[AdaptiveExhibitorRecord]) -> List[AdaptiveExhibitorRecord]:
            kept: List[AdaptiveExhibitorRecord] = []
            for adap_rec in source_list:
                leg = adap_rec.to_legacy_record()
                norm_r = normalize_record(leg)
                prov = getattr(adap_rec, "provenance_context", None)

                cls_res = classify_exhibitor_candidate(
                    name=norm_r.company_name,
                    source_url=prov.source_url if prov else (result.final_url or self.original_url),
                    booth=norm_r.booth,
                    hall=norm_r.hall,
                    website=str(norm_r.website) if norm_r.website else None,
                    detail_url=str(norm_r.detail_url) if norm_r.detail_url else None,
                    category=norm_r.category,
                    container_classes=list(prov.container_classes) if prov else None,
                    ancestor_classes=list(prov.ancestor_classes) if prov else None,
                    ancestor_ids=list(prov.ancestor_ids) if prov else None,
                    container_tag=prov.container_tag if prov else None,
                    surrounding_text=prov.surrounding_text if prov else None,
                    is_verified_api=bool(prov.is_verified_api) if prov else False,
                )
                audit_entry = cls_res.to_dict()
                if prov:
                    audit_entry["candidate_id"] = prov.candidate_id
                    audit_entry["extraction_method"] = prov.extraction_method
                classification_audit.append(audit_entry)

                if cls_res.action == "REJECT":
                    rejected_records.append({
                        "company_name": norm_r.company_name,
                        "raw_record": norm_r.model_dump(),
                        "rejection_reasons": list(cls_res.reasons),
                        "classification": audit_entry,
                    })
                    continue

                kept.append(adap_rec)
            return kept

        eligible_api = _classify_and_filter(list(self.api_records))
        eligible_browser = _classify_and_filter(list(self.browser_records))
        eligible_static = _classify_and_filter(list(self.static_records))
        pre_reconcile_rejected = len(rejected_records)
        pre_reconcile_kept = len(eligible_api) + len(eligible_browser) + len(eligible_static)

        engine = ReconciliationEngine()

        # Primary sources: Eligible API records (Tier 1)
        # Secondary sources: Eligible Browser & Static DOM records (Tier 3)
        primary = eligible_api
        secondary = eligible_browser + eligible_static

        reconciled_groups = engine.reconcile_sources(
            primary_records=primary,
            secondary_records=secondary,
            submitted_url=self.original_url,
        )

        final_adaptive = [group.record for group in reconciled_groups]
        self.final_reconciled_records = final_adaptive

        # Build authority-aware provenance lookup before converting to 19-field ExhibitorRecord
        from app.core.contracts import CandidateProvenance
        from app.extraction.normalizer import normalize_company_name

        def _provenance_authority_rank(p: CandidateProvenance) -> tuple[int, int, int, int, int]:
            return (
                1 if p.is_verified_api else 0,
                1 if p.extraction_method == EvidenceTier.TIER_1_VERIFIED_API.value else 0,
                1 if p.container_tag == "tr" else 0,
                len(p.container_classes or []),
                len(p.merged_from or []),
            )

        prov_by_key: dict[tuple[str, str], CandidateProvenance] = {}
        prov_by_name: dict[str, CandidateProvenance] = {}
        booths_by_name: dict[str, set[str]] = {}
        for adap_rec in final_adaptive:
            prov = getattr(adap_rec, "provenance_context", None)
            if isinstance(prov, CandidateProvenance):
                if prov.merged_from:
                    provenance_merged_count += len(prov.merged_from)
                cname_key = normalize_company_name(str(adap_rec.company_name.value or "")).lower()
                booth_val = str(adap_rec.booth.value or "").strip().lower() if adap_rec.booth and adap_rec.booth.value else ""
                booths_by_name.setdefault(cname_key, set()).add(booth_val)
                key = (cname_key, booth_val)
                existing_key_prov = prov_by_key.get(key)
                if existing_key_prov is None or _provenance_authority_rank(prov) > _provenance_authority_rank(existing_key_prov):
                    prov_by_key[key] = prov
                existing_name_prov = prov_by_name.get(cname_key)
                if existing_name_prov is None or _provenance_authority_rank(prov) > _provenance_authority_rank(existing_name_prov):
                    prov_by_name[cname_key] = prov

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

        # Bounded, REVIEW-Prioritized Detail Enrichment
        should_enrich = bool(getattr(self.raw_budget, "enrich_details", False))
        if should_enrich and result.records:
            rem_reqs = max(0, self.dual_budget.data_track.max_data_requests - self.dual_budget.current_data_requests)
            if rem_reqs > 0:
                raw_max_detail = getattr(self.raw_budget, "max_detail_requests", None) if hasattr(self.raw_budget, "max_detail_requests") else None
                effective_max_enrich = min(rem_reqs, raw_max_detail) if raw_max_detail is not None else rem_reqs

                priority_review: list[tuple[int, ExhibitorRecord]] = []
                priority_other: list[tuple[int, ExhibitorRecord]] = []
                no_detail: list[tuple[int, ExhibitorRecord]] = []

                for idx, rec in enumerate(result.records):
                    if not rec.detail_url:
                        no_detail.append((idx, rec))
                        continue
                    norm_rec = normalize_record(rec)
                    cname_k = normalize_company_name(norm_rec.company_name).lower()
                    booth_k = (norm_rec.booth or "").strip().lower()
                    p_ctx = prov_by_key.get((cname_k, booth_k)) or prov_by_key.get((cname_k, ""))
                    if p_ctx is None and len(booths_by_name.get(cname_k, set())) <= 1:
                        p_ctx = prov_by_name.get(cname_k)
                    pre_cls = classify_exhibitor_candidate(
                        name=norm_rec.company_name,
                        source_url=p_ctx.source_url if p_ctx else (result.final_url or self.original_url),
                        booth=norm_rec.booth,
                        hall=norm_rec.hall,
                        website=str(norm_rec.website) if norm_rec.website else None,
                        detail_url=str(norm_rec.detail_url) if norm_rec.detail_url else None,
                        category=norm_rec.category,
                        container_classes=list(p_ctx.container_classes) if p_ctx else None,
                        ancestor_classes=list(p_ctx.ancestor_classes) if p_ctx else None,
                        ancestor_ids=list(p_ctx.ancestor_ids) if p_ctx else None,
                        container_tag=p_ctx.container_tag if p_ctx else None,
                        surrounding_text=p_ctx.surrounding_text if p_ctx else None,
                        is_verified_api=bool(p_ctx.is_verified_api) if p_ctx else False,
                    )
                    if pre_cls.action == "REVIEW":
                        priority_review.append((idx, rec))
                    else:
                        priority_other.append((idx, rec))

                to_enrich_indexed = priority_review + priority_other
                if to_enrich_indexed:
                    import inspect
                    enrich_kwargs: Dict[str, Any] = {
                        "budget": self.raw_budget if isinstance(self.raw_budget, ScrapeBudget) else ScrapeBudget(
                            max_requests=self.dual_budget.data_track.max_data_requests,
                            timeout_seconds=getattr(self.dual_budget, "timeout_seconds", 15.0),
                        ),
                        "current_requests": self.dual_budget.current_data_requests,
                        "max_enrich": effective_max_enrich,
                    }
                    try:
                        if "job_id" in inspect.signature(enrich_records).parameters:
                            enrich_kwargs["job_id"] = self.job_id
                    except Exception:
                        pass
                    enriched_subset, detail_reqs = enrich_records(
                        [rec for _, rec in to_enrich_indexed],
                        **enrich_kwargs,
                    )
                    restored = list(result.records)
                    if len(enriched_subset) == len(to_enrich_indexed):
                        for (orig_idx, _), new_rec in zip(to_enrich_indexed, enriched_subset):
                            restored[orig_idx] = new_rec
                        result.records = restored
                    else:
                        result.records = enriched_subset + [rec for _, rec in no_detail]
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

        # Final post-enrichment classification & structural validation partitioning
        valid_records = []
        valid_classifications = []
        review_records = []
        seen_review_keys = set()
        final_classification_audit = []

        for r in cleaned_records:
            norm_r = normalize_record(r)
            is_valid, issues = validate_record(norm_r)
            cname_key = normalize_company_name(norm_r.company_name).lower()
            booth_key = (norm_r.booth or "").strip().lower()
            prov = prov_by_key.get((cname_key, booth_key)) or prov_by_key.get((cname_key, ""))
            if prov is None and len(booths_by_name.get(cname_key, set())) <= 1:
                prov = prov_by_name.get(cname_key)

            cls_res = classify_exhibitor_candidate(
                name=norm_r.company_name,
                source_url=prov.source_url if prov else (result.final_url or self.original_url),
                booth=norm_r.booth,
                hall=norm_r.hall,
                website=str(norm_r.website) if norm_r.website else None,
                detail_url=str(norm_r.detail_url) if norm_r.detail_url else None,
                category=norm_r.category,
                container_classes=list(prov.container_classes) if prov else None,
                ancestor_classes=list(prov.ancestor_classes) if prov else None,
                ancestor_ids=list(prov.ancestor_ids) if prov else None,
                container_tag=prov.container_tag if prov else None,
                surrounding_text=prov.surrounding_text if prov else None,
                is_verified_api=bool(prov.is_verified_api) if prov else False,
            )
            audit_entry = cls_res.to_dict()
            if prov:
                audit_entry["candidate_id"] = prov.candidate_id
                audit_entry["extraction_method"] = prov.extraction_method
            final_classification_audit.append(audit_entry)

            if cls_res.action == "REJECT":
                issues.extend(cls_res.reasons)
                rejected_records.append({
                    "company_name": norm_r.company_name,
                    "raw_record": norm_r.model_dump(),
                    "rejection_reasons": issues,
                    "classification": audit_entry,
                })
                continue

            if not is_valid:
                rejected_records.append({
                    "company_name": norm_r.company_name,
                    "raw_record": norm_r.model_dump(),
                    "rejection_reasons": issues,
                    "classification": audit_entry,
                })
                continue

            if cls_res.action == "REVIEW":
                rev_dedup_key = prov.candidate_id if prov else cname_key
                if rev_dedup_key not in seen_review_keys and cname_key not in seen_review_keys:
                    seen_review_keys.add(rev_dedup_key)
                    seen_review_keys.add(cname_key)
                    review_records.append({
                        "company_name": norm_r.company_name,
                        "raw_record": norm_r.model_dump(),
                        "candidate_id": prov.candidate_id if prov else None,
                        "provenance_summary": prov.to_summary().model_dump() if prov else None,
                        "classification": audit_entry,
                        "confidence": cls_res.confidence,
                        "reasons": list(cls_res.reasons),
                        "status": "PENDING_REVIEW",
                    })
                continue

            valid_records.append(norm_r)
            valid_classifications.append(audit_entry)

        self.observability["classification_audit"] = final_classification_audit or classification_audit
        self.observability["review_records"] = review_records
        self.observability["provenance_merged_count"] = provenance_merged_count

        # Deduplicate valid records while preserving accurate VERIFIED vs LIKELY counts
        deduped_records, dups_removed = deduplicate_with_stats(valid_records)
        result.records = deduped_records
        result.duplicates_removed += dups_removed
        result.rejected_records = rejected_records

        cls_by_name_booth: dict[tuple[str, str], str] = {}
        for rec_item, audit_item in zip(valid_records, valid_classifications):
            k = (
                normalize_company_name(rec_item.company_name).lower(),
                (rec_item.booth or "").strip().lower(),
            )
            cls_name = str(audit_item.get("classification") or "")
            if k not in cls_by_name_booth or cls_name == "VERIFIED_EXHIBITOR":
                cls_by_name_booth[k] = cls_name

        verified_keep_count = 0
        likely_keep_count = 0
        for rec_item in result.records:
            k = (
                normalize_company_name(rec_item.company_name).lower(),
                (rec_item.booth or "").strip().lower(),
            )
            if cls_by_name_booth.get(k) == "VERIFIED_EXHIBITOR":
                verified_keep_count += 1
            else:
                likely_keep_count += 1

        total_candidates = len(self.static_records) + len(self.api_records) + len(self.browser_records)
        reconciled_merges = max(0, pre_reconcile_kept - len(reconciled_groups))
        post_reconcile_rejected = max(0, len(rejected_records) - pre_reconcile_rejected)
        self.observability["phase4_accounting"] = {
            "static_input": len(self.static_records),
            "api_input": len(self.api_records),
            "browser_input": len(self.browser_records),
            "total_candidates": total_candidates,
            "pre_reconcile_rejected": pre_reconcile_rejected,
            "pre_reconcile_kept": pre_reconcile_kept,
            "reconciled_groups": len(reconciled_groups),
            "reconciled_merges": reconciled_merges,
            "post_reconcile_rejected": post_reconcile_rejected,
            "rejected_count": len(rejected_records),
            "review_count": len(review_records),
            "duplicates_removed": result.duplicates_removed,
            "final_keep_count": len(result.records),
            "verified_exhibitors": verified_keep_count,
            "likely_exhibitors": likely_keep_count,
        }

        # Quality evaluation
        pv_conf: Optional[float] = None
        if profile is not None:
            pv = getattr(profile, "page_verification", None)
            if isinstance(pv, dict):
                pos = float(pv.get("pos_score", 0) or 0)
                neg = float(pv.get("neg_score", 0) or 0)
                if pos > 0 or neg > 0:
                    pv_conf = round(max(0.0, pos) / max(1.0, pos + neg), 4)
            elif pv is not None:
                if hasattr(pv, "confidence") and getattr(pv, "confidence") is not None:
                    pv_conf = float(getattr(pv, "confidence"))
                else:
                    pos = float(getattr(pv, "pos_score", 0) or 0)
                    neg = float(getattr(pv, "neg_score", 0) or 0)
                    if pos > 0 or neg > 0:
                        pv_conf = round(max(0.0, pos) / max(1.0, pos + neg), 4)

        quality = evaluate_extraction_quality(
            records=result.records,
            duplicates_removed=result.duplicates_removed,
            pages_scraped=result.pages_scraped,
            expected_pages=None,
            expected_records=expected_total,
            budget_limited=getattr(self, "budget_limited", False) or self.dual_budget.is_exhausted()[0],
            classification_audit=self.observability.get("classification_audit"),
            review_count=len(review_records),
            page_verification_confidence=pv_conf,
        )
        result.quality = quality
        result.quality_status = quality.quality_status.value
        result.quality_score = quality.quality_score

        # Stage E: Completeness verification clarification (preserves QualityStatus & quality_score)
        is_budget_limited = getattr(self, "budget_limited", False) or self.dual_budget.is_exhausted()[0]
        if len(result.records) == 0:
            if review_records:
                completeness_verification = "PARTIAL"
                completeness_reason = (
                    f"{len(review_records)} potential exhibitor candidate(s) held for manual review; "
                    "0 automatically verified records."
                )
            else:
                completeness_verification = "NONE"
                completeness_reason = "0 verified exhibitor records were extracted."
        elif is_budget_limited or result.quality_status == "PARTIAL":
            completeness_verification = "PARTIAL"
            stop_detail = self.observability.get("stopping_reason")
            completeness_reason = (
                f"Scrape stopped early ({stop_detail}) and may be incomplete."
                if stop_detail
                else "Scrape was budget-limited or partial relative to discovered scope."
            )
        elif expected_total is not None and expected_total > 0:
            if len(result.records) >= expected_total:
                completeness_verification = "VERIFIED"
                completeness_reason = f"Extracted {len(result.records)} records matching expected total ({expected_total})."
            else:
                completeness_verification = "PARTIAL"
                completeness_reason = f"Extracted {len(result.records)} of {expected_total} expected records."
        else:
            completeness_verification = "UNVERIFIED"
            completeness_reason = "Expected directory total was not discovered; completeness cannot be independently verified."

        self.observability["completeness_verification"] = completeness_verification
        self.observability["completeness_reason"] = completeness_reason
        if "stopping_reason" not in self.observability:
            self.observability["stopping_reason"] = (
                "BUDGET_OR_LIMIT_REACHED" if is_budget_limited else "COMPLETED_CLEANLY"
            )

        # Stage D: Ensure API observability counts reflect Phase 2 + Phase 3 + final surviving API records
        self.observability.setdefault("api_config_records_filtered", 0)
        self.observability["api_record_count"] = len(self.api_records)
        api_name_keys = {
            normalize_company_name(str(rec.company_name.value or "")).lower()
            for rec in eligible_api
            if rec.company_name and rec.company_name.value
        }
        final_api_record_count = sum(
            1 for r in result.records
            if normalize_company_name(r.company_name).lower() in api_name_keys
        )
        self.observability["final_api_record_count"] = final_api_record_count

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
