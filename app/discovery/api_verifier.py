"""
Collection endpoint verifier and schema validator.
Tests candidate endpoints using single-probe verification, enforces speculative request ceilings,
and validates genuine exhibitor collections while rejecting facets, navigation, and telemetry.
"""

from dataclasses import dataclass, field
import json
import re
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

EXHIBITOR_SPECIFIC_IDENTITY_KEYS = {
    "company", "company_name", "companyname", "exhibitor",
    "exhibitor_name", "exhibitorname", "vendor", "stallcompanyname",
}

UI_CONFIG_KEYS = {
    "color", "colour", "hex", "rgb", "rgba", "font", "fontsize", "fontfamily",
    "background", "foreground", "theme", "styling", "css", "style", "branding",
    "token", "defaultvalue", "contrast", "embeddedservice", "chat", "widget",
    "tooltip", "placeholder", "consent", "optanon", "cookie", "gdpr", "ccpa", "duaa",
}

UI_CONFIG_NAME_RE = re.compile(
    r"^(?:input|fab|header|footer|nav|btn|button|bg|fg|primary|secondary|tertiary|"
    r"accent|border|font|text|icon|avatar|badge|modal|dialog|tooltip|scrollbar|"
    r"card|banner|logo)[A-Z][A-Za-z0-9_]*$"
)

UI_CONFIG_VALUE_TOKENS = frozenset({
    "height", "width", "font", "alert", "color", "colour", "theme",
    "background", "foreground", "border", "radius", "padding", "margin",
    "opacity", "shadow", "zindex", "breakpoint", "header", "footer", "fab",
    "button", "input", "primary", "secondary", "tertiary", "accent",
    "contrast", "icon", "avatar", "logo", "banner", "modal", "dialog",
    "tooltip", "scrollbar", "chat", "widget", "default", "layout",
    "orientation", "vertical", "horizontal", "light", "dark",
})

EXPLICIT_EXHIBITOR_EVIDENCE_KEYS = frozenset({
    "booth", "stand", "stall", "hall", "pavilion", "stand_number", "booth_number",
    "company_name", "companyname", "company", "exhibitor", "exhibitor_name",
    "exhibitorname", "post_title", "stallcompanyname", "website", "email", "phone",
    "address", "description",
})

_UI_VALUE_NAME_KEYS = frozenset({
    "name", "key", "id", "label", "type", "token", "setting", "property", "field",
})


def is_ui_config_item(item: dict[str, Any]) -> bool:
    """Return True if a single dict represents a UI theme / embedded-service config entry."""
    if not isinstance(item, dict) or not item:
        return False
    keys_lower = {str(k).lower() for k in item.keys()}
    if keys_lower & EXPLICIT_EXHIBITOR_EVIDENCE_KEYS:
        return False

    if any(
        k in UI_CONFIG_KEYS
        or any(tok in k for tok in ("color", "colour", "theme", "font", "background", "foreground", "embeddedservice", "styling"))
        for k in keys_lower
    ):
        return True

    for k, v in item.items():
        if not isinstance(v, str):
            continue
        vs = v.strip()
        if not vs:
            continue
        vl = vs.lower()
        kl = str(k).lower()
        if kl in _UI_VALUE_NAME_KEYS:
            if vl in UI_CONFIG_VALUE_TOKENS or UI_CONFIG_NAME_RE.match(vs):
                return True
        if vl.startswith("#") and len(vl) in (4, 7, 9):
            return True
        if vl.startswith(("rgb(", "rgba(", "hsl(", "hsla(")):
            return True
    return False


def is_ui_config_collection(dicts: list[dict[str, Any]]) -> bool:
    """Return True if a list of dicts is a configuration-only UI/theme collection."""
    if not dicts:
        return False
    sample = [d for d in dicts[:15] if isinstance(d, dict)]
    if not sample:
        return False
    if any({str(k).lower() for k in d.keys()} & EXPLICIT_EXHIBITOR_EVIDENCE_KEYS for d in sample):
        return False
    config_hits = sum(1 for d in sample if is_ui_config_item(d))
    if len(sample) == 1:
        return config_hits == 1
    return config_hits >= 2 and (config_hits / len(sample)) >= 0.4


@dataclass
class CollectionVerificationResult:
    is_verified: bool
    endpoint_url: str
    collection_key: Optional[str] = None
    records_sample: list[dict[str, Any]] = field(default_factory=list)
    initial_records: list[dict[str, Any]] = field(default_factory=list)
    initial_payload: Optional[Any] = None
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
                    initial_records=list(items),
                    initial_payload=payload,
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

        # Affirmative check 1: Identity Density (>= 65% of items must contain a valid company name)
        sample = items[:15]
        valid_identity_count = 0
        extracted_names: list[str] = []
        has_exhibitor_specific_key = False
        for item in sample:
            found_name = False
            for k, v in item.items():
                kl = k.lower()
                if kl in COMPANY_IDENTITY_KEYS and isinstance(v, str):
                    stripped = v.strip()
                    if _is_valid_company_name(stripped):
                        found_name = True
                        extracted_names.append(stripped)
                        if kl in EXHIBITOR_SPECIFIC_IDENTITY_KEYS:
                            has_exhibitor_specific_key = True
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

        # Reject generic lookup / dropdown / UI-config / consent datasets
        item_keys = set()
        for item in sample:
            item_keys.update(str(k).lower() for k in item.keys())
        if item_keys.issubset({
            "id", "name", "value", "text", "label", "code", "key", "type",
            "default", "defaultvalue", "enabled", "disabled", "visible", "hidden",
            "order", "sort", "state_id", "city_id", "country_id",
        }):
            return False

        if not has_business_attrs:
            if any(
                k in UI_CONFIG_KEYS or "color" in k or "theme" in k or "font" in k or "background" in k or "foreground" in k
                for k in item_keys
            ):
                return False
            if extracted_names:
                ui_token_hits = sum(1 for n in extracted_names if UI_CONFIG_NAME_RE.match(n))
                if (ui_token_hits / len(extracted_names)) >= 0.4:
                    return False

        return has_business_attrs or has_exhibitor_specific_key

    def _infer_pagination(self, payload: Any, endpoint_url: str, items_count: int = 0) -> tuple[str, Optional[int]]:
        """Infer pagination style and total records count from payload metadata and URL query."""
        parsed = urlparse(endpoint_url)
        query_str = (parsed.query or "").lower()

        total_count = None
        if isinstance(payload, dict):
            containers = [payload]
            for sub in ("pagination", "meta", "metaData", "metadata", "page_info", "pageInfo"):
                if isinstance(payload.get(sub), dict):
                    containers.append(payload[sub])

            for container in containers:
                for tk in ["total", "totalrecords", "totalRecords", "total_count", "totalCount", "total_records", "total_results", "totalResults", "nbHits", "count", "filtered"]:
                    if tk in container and isinstance(container[tk], int) and not isinstance(container[tk], bool):
                        total_count = container[tk]
                        break
                if total_count is not None:
                    break

            if total_count is not None and items_count >= total_count:
                return "NONE", total_count

            # Check next-link (top-level + HAL + JSON:API + nested metadata)
            for container in containers:
                for nk in ["next", "next_url", "nextUrl", "nextpage", "nextPage", "next_page_url", "nextPageUrl", "@odata.nextlink", "@odata.nextLink"]:
                    if nk in container and isinstance(container[nk], str) and container[nk].strip():
                        return "NEXT_LINK", total_count
            if isinstance(payload.get("_links"), dict):
                next_obj = payload["_links"].get("next")
                if isinstance(next_obj, dict) and isinstance(next_obj.get("href"), str) and next_obj["href"].strip():
                    return "NEXT_LINK", total_count
            if isinstance(payload.get("links"), dict):
                next_val = payload["links"].get("next")
                if isinstance(next_val, str) and next_val.strip():
                    return "NEXT_LINK", total_count

            # Check cursor
            for container in containers:
                for ck in ["cursor", "nextcursor", "nextCursor", "next_cursor", "nexttoken", "nextToken", "next_token", "continuationtoken", "continuationToken", "endcursor", "endCursor", "token", "after"]:
                    if ck in container and container[ck]:
                        return "CURSOR", total_count

            # Check explicit completion boolean
            for container in containers:
                for flag in ("has_more", "hasMore", "hasNextPage", "has_next"):
                    if container.get(flag) is False:
                        return "NONE", total_count

        if any(p in query_str for p in ["cursor=", "after=", "pagetoken=", "next_cursor=", "continuation=", "token="]):
            return "CURSOR", total_count

        if any(p in query_str for p in ["offset=", "start=", "skip="]):
            return "OFFSET", total_count

        return "PAGE_NUMBER", total_count
