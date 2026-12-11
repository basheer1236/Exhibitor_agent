"""
Adaptive API pagination engine.
Supports page-number, offset-limit, cursor, and next-link pagination.
Enforces pre-flight budget checks, detects URL and payload content loops,
and halts immediately on HTTP 429 without retries.
"""

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from app.core.budget import DualTrackBudget
from app.discovery.api_surface import sanitize_request_headers_for_target
from app.discovery.http import (
    HTTPClientError,
    HTTPStatusError,
    HTTPTimeoutError,
    ResponseTooLargeError,
    fetch_url,
)
from app.guardrails.url import SecurityError


class PaginationStyle(str, Enum):
    PAGE_NUMBER = "PAGE_NUMBER"
    OFFSET = "OFFSET"
    CURSOR = "CURSOR"
    NEXT_LINK = "NEXT_LINK"


class PaginationStatus(str, Enum):
    COMPLETED_END_OF_COLLECTION = "COMPLETED_END_OF_COLLECTION"
    HALTED_BUDGET_EXHAUSTED = "HALTED_BUDGET_EXHAUSTED"
    HALTED_RATE_LIMITED = "HALTED_RATE_LIMITED"
    HALTED_LOOP_DETECTED = "HALTED_LOOP_DETECTED"
    HALTED_TRANSPORT_ERROR = "HALTED_TRANSPORT_ERROR"
    HALTED_PAGE_LIMIT = "HALTED_PAGE_LIMIT"


@dataclass
class AdaptivePaginationResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    pages_fetched: int = 0
    requests_made: int = 0
    status: PaginationStatus = PaginationStatus.COMPLETED_END_OF_COLLECTION
    termination_reason: str = ""
    expected_total: Optional[int] = None


class AdaptiveAPIPaginator:
    """
    Executes adaptive multi-style pagination with strict pre-flight budget checks,
    anti-loop content hashing, and immediate halt on HTTP 429.
    """

    def __init__(self, base_url: str):
        self.base_url = base_url

    def paginate(
        self,
        endpoint_url: str,
        style: PaginationStyle,
        budget: DualTrackBudget,
        collection_key: Optional[str] = None,
        initial_records: Optional[list[dict[str, Any]]] = None,
        initial_payload: Optional[dict[str, Any]] = None,
    ) -> AdaptivePaginationResult:
        """
        Paginates an API collection up to budget limits.
        Checks budget.record_data_request() before every network call.
        """
        all_records: list[dict[str, Any]] = list(initial_records or [])
        seen_urls: set[str] = set()
        seen_payload_hashes: set[str] = set()

        pages_fetched = 1 if initial_records else 0
        requests_made = 0

        # Record hash of initial payload if provided
        if initial_records:
            initial_hash = self._compute_records_hash(initial_records)
            seen_payload_hashes.add(initial_hash)
            seen_urls.add(self._canonicalize_url(endpoint_url))

        # Detect pagination parameters
        current_url = endpoint_url
        page_num = 1
        offset = 0
        try:
            parsed_ep = urlparse(endpoint_url)
            ep_qs = parse_qs(parsed_ep.query, keep_blank_values=True)
            for off_k in ("offset", "start", "skip"):
                if off_k in ep_qs and ep_qs[off_k]:
                    offset = int(ep_qs[off_k][0])
                    break
        except (ValueError, TypeError):
            offset = 0
        cursor_token: Optional[str] = None
        next_link_url: Optional[str] = None
        last_payload: Any = initial_payload
        known_total: Optional[int] = self._extract_total_count(initial_payload)

        if style == PaginationStyle.NEXT_LINK and initial_payload:
            next_link_url = self._extract_next_link(initial_payload, current_url)
        elif style == PaginationStyle.CURSOR and initial_payload:
            cursor_token = self._extract_cursor_token(initial_payload)

        # Main pagination loop
        while True:
            # 1. Budget and ceiling checks
            if len(all_records) >= budget.max_records:
                is_complete = self._has_explicit_completion(
                    last_payload, style, known_total, len(all_records), next_link_url, cursor_token
                )
                return AdaptivePaginationResult(
                    records=all_records[:budget.max_records],
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.COMPLETED_END_OF_COLLECTION if is_complete else PaginationStatus.HALTED_BUDGET_EXHAUSTED,
                    termination_reason="END_OF_COLLECTION_REACHED" if is_complete else "MAX_RECORDS_REACHED",
                    expected_total=known_total,
                )

            if pages_fetched >= budget.max_pages:
                is_complete = self._has_explicit_completion(
                    last_payload, style, known_total, len(all_records), next_link_url, cursor_token
                )
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.COMPLETED_END_OF_COLLECTION if is_complete else PaginationStatus.HALTED_PAGE_LIMIT,
                    termination_reason="END_OF_COLLECTION_REACHED" if is_complete else f"MAX_PAGES_REACHED ({pages_fetched}/{budget.max_pages})",
                    expected_total=known_total,
                )

            if pages_fetched > 0 and self._has_explicit_completion(
                last_payload, style, known_total, len(all_records), next_link_url, cursor_token
            ):
                break

            # Determine next target URL
            if pages_fetched == 0:
                target_url = endpoint_url
            elif style == PaginationStyle.PAGE_NUMBER:
                page_num += 1
                target_url = self._build_page_number_url(endpoint_url, page_num)
            elif style == PaginationStyle.OFFSET:
                step = len(initial_records) if initial_records and len(initial_records) > 0 else 20
                offset += step
                target_url = self._build_offset_url(endpoint_url, offset)
            elif style == PaginationStyle.CURSOR:
                if not cursor_token:
                    break
                target_url = self._build_cursor_url(endpoint_url, cursor_token)
            elif style == PaginationStyle.NEXT_LINK:
                if not next_link_url:
                    break
                target_url = next_link_url
            else:
                break

            canonical_target = self._canonicalize_url(target_url)

            # 2. Repeated URL detection (Anti-loop guard)
            if canonical_target in seen_urls:
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_LOOP_DETECTED,
                    termination_reason=f"REPEATED_URL_DETECTED: {target_url}",
                )
            seen_urls.add(canonical_target)

            # 3. Pre-flight budget check (MANDATORY: do NOT call transport if budget rejects!)
            if not budget.record_data_request():
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_BUDGET_EXHAUSTED,
                    termination_reason="BUDGET_DATA_REQUEST_LIMIT_REACHED",
                )

            requests_made += 1
            headers = sanitize_request_headers_for_target(target_url, self.base_url)

            try:
                resp = fetch_url(
                    url=target_url,
                    timeout=budget.data_track.per_request_timeout_seconds,
                    headers=headers,
                )
            except (SecurityError, HTTPStatusError, HTTPTimeoutError, ResponseTooLargeError, HTTPClientError) as exc:
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_TRANSPORT_ERROR,
                    termination_reason=f"TRANSPORT_ERROR: {type(exc).__name__}",
                )

            # 4. Explicit HTTP 429 Rate-Limit Check
            if resp.status_code == 429:
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_RATE_LIMITED,
                    termination_reason="HTTP_429_TOO_MANY_REQUESTS_HALTED_WITHOUT_RETRIES",
                )

            if resp.status_code != 200:
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_TRANSPORT_ERROR,
                    termination_reason=f"HTTP_STATUS_{resp.status_code}",
                )

            try:
                payload = resp.json()
            except Exception:
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_TRANSPORT_ERROR,
                    termination_reason="INVALID_JSON_RESPONSE",
                )

            # Extract records from payload
            page_records = self._extract_records_from_payload(payload, collection_key)
            if not page_records:
                # End of collection reached naturally
                break

            # 5. Repeated Content Hash Loop Detection
            payload_hash = self._compute_records_hash(page_records)
            if payload_hash in seen_payload_hashes:
                return AdaptivePaginationResult(
                    records=all_records,
                    pages_fetched=pages_fetched,
                    requests_made=requests_made,
                    status=PaginationStatus.HALTED_LOOP_DETECTED,
                    termination_reason="REPEATED_CONTENT_HASH_LOOP_DETECTED",
                )
            seen_payload_hashes.add(payload_hash)

            all_records.extend(page_records)
            pages_fetched += 1
            last_payload = payload
            page_total = self._extract_total_count(payload)
            if page_total is not None:
                known_total = page_total

            # Prepare next parameters
            if style == PaginationStyle.NEXT_LINK:
                next_link_url = self._extract_next_link(payload, target_url)
            elif style == PaginationStyle.CURSOR:
                cursor_token = self._extract_cursor_token(payload)

        return AdaptivePaginationResult(
            records=all_records,
            pages_fetched=pages_fetched,
            requests_made=requests_made,
            status=PaginationStatus.COMPLETED_END_OF_COLLECTION,
            termination_reason="END_OF_COLLECTION_REACHED",
            expected_total=known_total,
        )

    def _extract_total_count(self, payload: Any) -> Optional[int]:
        """Extract reliable total record count from API metadata if present."""
        if not isinstance(payload, dict):
            return None
        containers = [payload]
        for sub in ("pagination", "meta", "page_info", "pageInfo"):
            if isinstance(payload.get(sub), dict):
                containers.append(payload[sub])
        for container in containers:
            for key in ("total", "total_count", "totalCount", "total_records", "totalRecords", "total_results", "totalResults", "nbHits"):
                val = container.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val
        return None

    def _has_explicit_completion(
        self,
        payload: Any,
        style: PaginationStyle,
        total_count: Optional[int],
        collected_count: int,
        next_link_url: Optional[str],
        cursor_token: Optional[str],
    ) -> bool:
        """Return True only when reliable API metadata indicates the collection ended."""
        if isinstance(payload, dict):
            containers = [payload]
            for sub in ("pagination", "meta", "page_info", "pageInfo"):
                if isinstance(payload.get(sub), dict):
                    containers.append(payload[sub])
            for container in containers:
                for flag in ("has_more", "hasMore", "hasNextPage", "has_next"):
                    if container.get(flag) is False:
                        return True
        if style == PaginationStyle.NEXT_LINK and payload is not None and next_link_url is None:
            return True
        if style == PaginationStyle.CURSOR and payload is not None and cursor_token is None:
            return True
        if total_count is not None and collected_count >= total_count:
            return True
        return False

    def _extract_records_from_payload(self, payload: Any, collection_key: Optional[str]) -> list[dict[str, Any]]:
        """Extract array of entity dictionaries from payload."""
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]

        if isinstance(payload, dict):
            if collection_key and collection_key in payload and isinstance(payload[collection_key], list):
                return [item for item in payload[collection_key] if isinstance(item, dict)]

            for k in ["data", "results", "items", "records", "exhibitors", "companies", "hits"]:
                if k in payload and isinstance(payload[k], list):
                    return [item for item in payload[k] if isinstance(item, dict)]

        return []

    def _extract_next_link(self, payload: dict[str, Any], current_url: str) -> Optional[str]:
        """Extract next page link from HAL, JSON:API, or standard pagination metadata."""
        if not isinstance(payload, dict):
            return None

        containers = [payload]
        for sub in ("pagination", "meta", "page_info", "pageInfo"):
            if isinstance(payload.get(sub), dict):
                containers.append(payload[sub])

        # Direct next keys
        for container in containers:
            for nk in ["next", "next_url", "nextUrl", "next_page_url", "nextPageUrl", "nextpage", "nextPage", "@odata.nextlink", "@odata.nextLink"]:
                if nk in container and isinstance(container[nk], str) and container[nk].strip():
                    return urljoin(current_url, container[nk].strip())

        # HAL links: _links.next.href
        if "_links" in payload and isinstance(payload["_links"], dict):
            next_obj = payload["_links"].get("next")
            if isinstance(next_obj, dict) and "href" in next_obj:
                return urljoin(current_url, str(next_obj["href"]).strip())

        # JSON:API links: links.next
        if "links" in payload and isinstance(payload["links"], dict):
            next_val = payload["links"].get("next")
            if isinstance(next_val, str) and next_val.strip():
                return urljoin(current_url, next_val.strip())

        return None

    def _extract_cursor_token(self, payload: dict[str, Any]) -> Optional[str]:
        """Extract next cursor token from metadata."""
        if not isinstance(payload, dict):
            return None

        containers = [payload]
        for sub in ("pagination", "meta", "page_info", "pageInfo"):
            if isinstance(payload.get(sub), dict):
                containers.append(payload[sub])

        for container in containers:
            for ck in [
                "nextcursor", "nextCursor", "next_cursor",
                "nexttoken", "nextToken", "next_token",
                "continuationtoken", "continuationToken",
                "endcursor", "endCursor",
                "cursor", "token", "after",
            ]:
                if ck in container and container[ck]:
                    return str(container[ck]).strip()

        return None

    def _build_page_number_url(self, base_url: str, page_num: int) -> str:
        parsed = urlparse(base_url)
        query = parse_qs(parsed.query, keep_blank_values=True)

        param = "page"
        for p in ["page", "pageNumber", "pageNo", "pageIndex", "p"]:
            if p in query:
                param = p
                break

        query[param] = [str(page_num)]
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(query, doseq=True), parsed.fragment))

    def _build_offset_url(self, base_url: str, offset: int) -> str:
        parsed = urlparse(base_url)
        query = parse_qs(parsed.query, keep_blank_values=True)

        param = "offset"
        for p in ["offset", "start", "skip"]:
            if p in query:
                param = p
                break

        query[param] = [str(offset)]
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(query, doseq=True), parsed.fragment))

    def _build_cursor_url(self, base_url: str, cursor_token: str) -> str:
        parsed = urlparse(base_url)
        query = parse_qs(parsed.query, keep_blank_values=True)

        param = "cursor"
        for p in ["cursor", "token", "after", "continuation", "pageToken", "next_token", "next_cursor"]:
            if p in query:
                param = p
                break

        query[param] = [cursor_token]
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(query, doseq=True), parsed.fragment))

    def _compute_records_hash(self, records: list[dict[str, Any]]) -> str:
        """Computes a deterministic hash of the primary identifiers and names in a page."""
        tokens = []
        for r in records:
            id_val = str(r.get("id") or r.get("exhibitor_id") or r.get("company_id") or "")
            name_val = str(r.get("name") or r.get("company_name") or r.get("company") or "")
            tokens.append(f"{id_val}:{name_val}")
        payload_str = "|".join(tokens)
        return hashlib.md5(payload_str.encode("utf-8")).hexdigest()

    def _canonicalize_url(self, url: str) -> str:
        """Strip trailing slashes, fragments, and empty query tokens for clean loop detection."""
        parsed = urlparse(url)
        return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), parsed.params, parsed.query, ""))
