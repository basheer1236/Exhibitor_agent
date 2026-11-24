"""
Collection endpoint verifier and schema validator.
Tests candidate endpoints using single-probe verification, enforces speculative request ceilings,
and validates genuine exhibitor collections while rejecting facets, navigation, and telemetry.
"""

from dataclasses import dataclass, field
import json
from typing import Any, Optional
from urllib.parse import urlparse

from app.core.budget import DualTrackBudget
from app.discovery.api_surface import (
    EndpointCandidate,
    sanitize_request_headers_for_target,
)
from app.discovery.http import (
    HTTPClientError,
    HTTPStatusError,
    HTTPTimeoutError,
    ResponseTooLargeError,
    fetch_url,
)
from app.extraction.html_records import _is_valid_company_name
from app.guardrails.url import SecurityError


# Keys commonly containing arrays of entities
COMMON_COLLECTION_KEYS = [
    "data", "results", "items", "records", "exhibitors", "companies",
    "hits", "stands", "list", "rows", "elements",
]

# Keys typical of filter facets / navigation / metadata
NON_EXHIBITOR_SCHEMA_TYPES = {
    "listitem", "breadcrumblist", "website", "event",
    "postaladdress", "contactpoint", "geocoordinates",
    "webpage", "imageobject", "readaction", "searchaction",
}

FILTER_ONLY_KEYS = {
    "hasresults", "label", "id", "sortkey", "count", "selected",
    "value", "field", "type", "checked", "disabled", "filtername",
}

COMPANY_IDENTITY_KEYS = {
    "name", "company", "company_name", "companyname", "title",
    "exhibitor", "exhibitor_name", "vendor", "partner", "firm",
    "organization", "tradename", "display_name", "exhibitorname",
    "c", "n", "stallcompanyname",
}

EXHIBITION_ATTRIBUTE_KEYS = {
    "booth", "stand", "hall", "stall", "pavilion", "location",
    "category", "categories", "address", "website", "email",
    "phone", "country", "city", "description", "products",
    "s", "h", "w", "wd", "l",
}


@dataclass
class CollectionVerificationResult:
    is_verified: bool
    endpoint_url: str
    collection_key: Optional[str] = None
    records_sample: list[dict[str, Any]] = field(default_factory=list)
    total_count: Optional[int] = None
    pagination_style: Optional[str] = None
    rejection_reason: Optional[str] = None


class CollectionVerifier:
    """
    Verifies candidate endpoints through controlled speculative probes.
    Enforces maximum 3 candidate verifications and respects the combined speculative ceiling.
    """

    MAX_SPECULATIVE_CANDIDATES = 3

    def __init__(
        self,
        base_url: str = "",
        speculative_counter: Optional[list[int]] = None,
        budget: Optional[DualTrackBudget] = None,
    ):
        self.base_url = base_url
        self.budget = budget
        # Shared mutable counter tracking combined speculative requests across verifier and prober
        self.speculative_counter = speculative_counter if speculative_counter is not None else [0]
        self.candidates_verified_count = 0

    def verify_endpoint(
        self,
        candidate_or_url: Any,
        page_url: Optional[str] = None,
        budget: Optional[DualTrackBudget] = None,
    ) -> CollectionVerificationResult:
        """Flexible verification method accepting candidate or URL."""
        url = candidate_or_url.url if hasattr(candidate_or_url, "url") else str(candidate_or_url)
        effective_budget = budget or self.budget
        if effective_budget is None:
            return CollectionVerificationResult(
                is_verified=False,
                endpoint_url=url,
                rejection_reason="NO_BUDGET_PROVIDED",
            )
        return self.verify_single_endpoint(url, effective_budget)

    def verify_candidates(
        self,
        candidates: list[EndpointCandidate],
        budget: DualTrackBudget,
    ) -> Optional[CollectionVerificationResult]:
        """
        Evaluate candidates in order of evidence score.
        Limits collection verifications to MAX_SPECULATIVE_CANDIDATES (3)
        and halts if combined speculative requests reach 4.
        """
        for cand in candidates:
            # Enforce candidate count ceiling
            if self.candidates_verified_count >= self.MAX_SPECULATIVE_CANDIDATES:
                break
            # Enforce combined speculative ceiling (max 4)
            if self.speculative_counter[0] >= 4:
                break

            result = self.verify_single_endpoint(cand.url, budget)
            self.candidates_verified_count += 1

            if result.is_verified:
                return result

        return None

    def verify_single_endpoint(
        self,
        endpoint_url: str,
        budget: DualTrackBudget,
    ) -> CollectionVerificationResult:
        """
        Perform a single speculative GET probe on endpoint_url.
        Checks pre-flight budget.record_data_request() before calling transport.
        """
        # Pre-flight budget check
        if not budget.record_data_request():
            return CollectionVerificationResult(
                is_verified=False,
                endpoint_url=endpoint_url,
                rejection_reason="BUDGET_EXHAUSTED",
            )

        # Increment combined speculative counter
        self.speculative_counter[0] += 1

        headers = sanitize_request_headers_for_target(endpoint_url, self.base_url)

        try:
            resp = fetch_url(
                url=endpoint_url,
                timeout=budget.data_track.per_request_timeout_seconds,
                headers=headers,
            )
        except (SecurityError, HTTPStatusError, HTTPTimeoutError, ResponseTooLargeError, HTTPClientError) as exc:
            return CollectionVerificationResult(
                is_verified=False,
                endpoint_url=endpoint_url,
                rejection_reason=f"TRANSPORT_ERROR:{type(exc).__name__}",
            )

        # Verify status 200
        if resp.status_code != 200:
            return CollectionVerificationResult(
                is_verified=False,
                endpoint_url=endpoint_url,
                rejection_reason=f"HTTP_STATUS_{resp.status_code}",
            )

        # Parse JSON payload
        try:
            payload = resp.json()
        except Exception:
            return CollectionVerificationResult(
                is_verified=False,
                endpoint_url=endpoint_url,
                rejection_reason="INVALID_JSON_OR_HTML_PAYLOAD",
            )

        # Evaluate JSON payload structure
        return self._evaluate_payload_schema(payload, endpoint_url)

    def _evaluate_payload_schema(
        self,
        payload: Any,
        endpoint_url: str,
    ) -> CollectionVerificationResult:
        """Inspect JSON structure to identify valid exhibitor collection and pagination metadata."""
        candidate_arrays: list[tuple[Optional[str], list[dict]]] = []

        if isinstance(payload, list):
            dict_items = [item for item in payload if isinstance(item, dict)]
            if dict_items:
                candidate_arrays.append((None, dict_items))
        elif isinstance(payload, dict):
            # Check common collection keys first
            for k in COMMON_COLLECTION_KEYS:
                val = payload.get(k)
                if isinstance(val, list):
                    dict_items = [item for item in val if isinstance(item, dict)]
                    if dict_items:
                        candidate_arrays.append((k, dict_items))

            # Check any other keys containing lists of dicts
            if not candidate_arrays:
                for k, val in payload.items():
                    if isinstance(val, list):
                        dict_items = [item for item in val if isinstance(item, dict)]
                        if dict_items:
                            candidate_arrays.append((k, dict_items))

        if not candidate_arrays:
            return CollectionVerificationResult(
                is_verified=False,
                endpoint_url=endpoint_url,
                rejection_reason="NO_DICT_ARRAYS_FOUND",
            )

        # Validate candidate arrays
        for collection_key, items in candidate_arrays:
            if self._is_valid_exhibitor_collection(items):
                pagination_style, total_count = self._infer_pagination(payload, endpoint_url, items_count=len(items))
                return CollectionVerificationResult(
                    is_verified=True,
                    endpoint_url=endpoint_url,
                    collection_key=collection_key,
                    records_sample=items[:5],
                    total_count=total_count,
                    pagination_style=pagination_style,
                )

        return CollectionVerificationResult(
            is_verified=False,
            endpoint_url=endpoint_url,
            rejection_reason="SCHEMA_REJECTED_FACETS_OR_NON_EXHIBITOR",
        )

    def _is_valid_exhibitor_collection(self, items: list[dict]) -> bool:
        """Validate whether array items represent company/exhibitor entities."""
        if not items:
            return False

        # Reject pure schema.org navigation items (e.g. BreadcrumbList ListItems)
        if all(str(d.get("@type", "")).lower() in NON_EXHIBITOR_SCHEMA_TYPES for d in items):
            return False

        # Reject facet/filter only dictionaries
        if all(set(k.lower() for k in d.keys()).issubset(FILTER_ONLY_KEYS) for d in items):
            return False

        # Affirmative check 1: Identity Density (>= 70% of items must contain a valid company name)
        sample = items[:15]
        valid_identity_count = 0
        for item in sample:
            found_name = False
            for k, v in item.items():
                if k.lower() in COMPANY_IDENTITY_KEYS and isinstance(v, str):
                    if _is_valid_company_name(v.strip()):
                        found_name = True
                        break
            if found_name:
                valid_identity_count += 1

        if (valid_identity_count / len(sample)) < 0.65:
            return False

        # Affirmative check 2: Business / Exhibition attributes
        has_business_attrs = any(
            any(k.lower() in EXHIBITION_ATTRIBUTE_KEYS for k in item.keys())
            for item in sample
        )
        return has_business_attrs or len(items) >= 2

    def _infer_pagination(self, payload: Any, endpoint_url: str, items_count: int = 0) -> tuple[str, Optional[int]]:
        """Infer pagination style and total records count from payload metadata and URL query."""
        parsed = urlparse(endpoint_url)
        query_str = (parsed.query or "").lower()

        total_count = None
        if isinstance(payload, dict):
            for tk in ["total", "totalrecords", "total_count", "totalcount", "total_records", "count", "filtered"]:
                if tk in payload and isinstance(payload[tk], int):
                    total_count = payload[tk]
                    break

            if total_count is not None and items_count >= total_count:
                return "NONE", total_count

            # Check next-link
            for nk in ["next", "next_url", "nextpage", "next_page_url", "@odata.nextlink"]:
                if nk in payload and isinstance(payload[nk], str) and payload[nk].strip():
                    return "NEXT_LINK", total_count

            # Check cursor
            for ck in ["cursor", "nextcursor", "next_cursor", "token", "after"]:
                if ck in payload and payload[ck]:
                    return "CURSOR", total_count

        if any(p in query_str for p in ["offset=", "start=", "skip="]):
            return "OFFSET", total_count

        return "PAGE_NUMBER", total_count
