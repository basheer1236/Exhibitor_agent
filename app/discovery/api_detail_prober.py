"""
Evidence-backed detail endpoint prober and template validator.
Validates candidate detail endpoints using a single representative probe,
enforces the multi-factor verification decision tree, and distinguishes
concrete observed URLs from reusable batch templates.
"""

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from app.core.budget import DualTrackBudget
from app.discovery.api_surface import sanitize_request_headers_for_target
from app.discovery.http import (
    HTTPClientError,
    HTTPStatusError,
    HTTPTimeoutError,
    ResponseTooLargeError,
    fetch_url,
)
from app.extraction.normalizer import normalize_company_name
from app.guardrails.url import SecurityError


class DetailVerificationOutcome(str, Enum):
    VERIFIED = "VERIFIED"                                # Matching ID + consistent company name -> Reusable template
    SINGLE_ENTITY_MATCH = "SINGLE_ENTITY_MATCH"          # Missing ID + matching name + sufficient evidence -> Single-use only
    IDENTITY_CONFLICT = "IDENTITY_CONFLICT"              # Matching ID + conflicting company name -> Reject template
    UNRESOLVED_AMBIGUOUS = "UNRESOLVED_AMBIGUOUS"        # Missing ID + matching name + insufficient evidence -> Ambiguous, reject
    REJECTED = "REJECTED"                                # HTTP failure, invalid JSON, or neither matches


@dataclass
class DetailEndpointProbeResult:
    outcome: DetailVerificationOutcome
    template_url: Optional[str] = None
    sample_entity_id: Optional[str] = None
    probe_url: str = ""
    is_reusable_template: bool = False
    verified_payload: Optional[dict[str, Any]] = None
    log_reason: str = ""


# Common ID keys in collection items
ENTITY_ID_KEYS = [
    "id", "exhibitor_id", "exhibitorid", "company_id", "companyid",
    "exhid", "stand_id", "standid", "slug", "code",
]

# Business / contact fields providing corroborating evidence
CORROBORATING_FIELDS = [
    "booth", "stand", "hall", "stall", "email", "phone",
    "website", "address", "city", "country", "postal_code",
]


class APIDetailProber:
    """
    Probes candidate detail endpoints using an evidence-based single probe.
    Enforces that unobserved patterns are never synthesized and non-matching
    probes never authorize batch detail requests.
    """

    def __init__(self, base_url: str, speculative_counter: Optional[list[int]] = None):
        self.base_url = base_url
        self.speculative_counter = speculative_counter if speculative_counter is not None else [0]

    def discover_detail_patterns_from_evidence(
        self,
        html: str,
        collection_sample: list[dict[str, Any]],
        collection_endpoint_url: str,
    ) -> list[tuple[str, bool]]:
        """
        Locate evidence-backed detail patterns from scripts, collection metadata, or HTML.
        Returns list of (url_pattern, is_template_flag).
        """
        discovered: list[tuple[str, bool]] = []

        # 1. Inspect collection item metadata: detail_url, _links, url
        if collection_sample:
            first_item = collection_sample[0]
            for lk in ["detail_url", "detailurl", "detail_link", "profile_url", "href"]:
                if lk in first_item and isinstance(first_item[lk], str) and first_item[lk].strip():
                    raw_val = first_item[lk].strip()
                    # If it contains an ID placeholder or concrete ID
                    discovered.append((urljoin(collection_endpoint_url, raw_val), False))

            # HAL / JSON:API links
            if "_links" in first_item and isinstance(first_item["_links"], dict):
                self_link = first_item["_links"].get("self", {})
                if isinstance(self_link, dict) and "href" in self_link:
                    discovered.append((urljoin(collection_endpoint_url, str(self_link["href"])), False))

        # 2. Inspect script blocks for explicit parameterized template strings
        # e.g. var detailUrl = '/api/exhibitor/' + id or url: '/api/company?id=' + compId
        script_template_regex = re.compile(
            r"""(?:detailUrl|profileUrl|companyUrl|detail_url|exhibitorUrl)\s*=\s*['"]([^'"]+)['"]\s*\+\s*(?:[a-zA-Z0-9_]+\.)?([a-zA-Z0-9_]+)""",
            re.IGNORECASE,
        )
        for m in script_template_regex.finditer(html):
            base_part = m.group(1).strip()
            # Normalize to template with {id}
            if "?" in base_part and not base_part.endswith("="):
                template = f"{base_part}={{{m.group(2)}}}"
            elif base_part.endswith(("/", "=")):
                template = f"{base_part}{{{m.group(2)}}}"
            else:
                template = f"{base_part}/{{{m.group(2)}}}"
            discovered.append((urljoin(self.base_url, template), True))

        # 3. Check for observable data-detail-template attribute in HTML
        data_template_regex = re.compile(
            r"""data-(?:detail-template|detail-api|profile-template)\s*=\s*['"]([^'"]+)['"]""",
            re.IGNORECASE,
        )
        for m in data_template_regex.finditer(html):
            template_val = m.group(1).strip()
            discovered.append((urljoin(self.base_url, template_val), True))

        return discovered

    def probe_representative_entity(
        self,
        candidate_pattern: str,
        is_template: bool,
        sample_record: dict[str, Any],
        budget: DualTrackBudget,
    ) -> DetailEndpointProbeResult:
        """
        Executes a single representative probe against sample_record.
        Evaluates the four-outcome decision tree:
        - Case A: Matching ID + Consistent Name -> VERIFIED (reusable template)
        - Case B: Matching ID + Conflicting Name -> IDENTITY_CONFLICT (reject)
        - Case C: Missing ID + Matching Name + Corroborating Evidence -> SINGLE_ENTITY_MATCH
        - Case C2: Missing ID + Matching Name + Insufficient Evidence -> UNRESOLVED_AMBIGUOUS (reject)
        - Case D: Neither Matches -> REJECTED
        """
        # Extract sample ID and company name
        sample_id = None
        for ik in ENTITY_ID_KEYS:
            if ik in sample_record and sample_record[ik]:
                sample_id = str(sample_record[ik]).strip()
                break

        sample_name = None
        for nk in ["name", "company_name", "companyname", "company", "title"]:
            if nk in sample_record and sample_record[nk]:
                sample_name = str(sample_record[nk]).strip()
                break

        # Synthesize probe URL
        if is_template and sample_id:
            probe_url = re.sub(r"\{[a-zA-Z0-9_]+\}", sample_id, candidate_pattern)
        else:
            probe_url = candidate_pattern

        # Pre-flight budget check
        if not budget.record_data_request():
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.REJECTED,
                probe_url=probe_url,
                log_reason="BUDGET_EXHAUSTED",
            )

        # Enforce combined speculative ceiling (max 4)
        if self.speculative_counter[0] >= 4:
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.REJECTED,
                probe_url=probe_url,
                log_reason="SPECULATIVE_CEILING_EXHAUSTED",
            )

        self.speculative_counter[0] += 1

        headers = sanitize_request_headers_for_target(probe_url, self.base_url)

        try:
            resp = fetch_url(
                url=probe_url,
                timeout=budget.data_track.per_request_timeout_seconds,
                headers=headers,
            )
        except (SecurityError, HTTPStatusError, HTTPTimeoutError, ResponseTooLargeError, HTTPClientError) as exc:
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.REJECTED,
                probe_url=probe_url,
                log_reason=f"TRANSPORT_ERROR:{type(exc).__name__}",
            )

        if resp.status_code != 200:
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.REJECTED,
                probe_url=probe_url,
                log_reason=f"HTTP_STATUS_{resp.status_code}",
            )

        try:
            payload = resp.json()
        except Exception:
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.REJECTED,
                probe_url=probe_url,
                log_reason="INVALID_JSON_PAYLOAD",
            )

        # Unwrap single-entity dictionary if nested
        entity_dict = payload
        if isinstance(payload, dict):
            for k in ["data", "result", "exhibitor", "company", "detail"]:
                if k in payload and isinstance(payload[k], dict):
                    entity_dict = payload[k]
                    break
        elif isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
            entity_dict = payload[0]

        if not isinstance(entity_dict, dict):
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.REJECTED,
                probe_url=probe_url,
                log_reason="PAYLOAD_NOT_DICTIONARY",
            )

        # Extract returned entity ID and name
        returned_id = None
        for ik in ENTITY_ID_KEYS:
            if ik in entity_dict and entity_dict[ik]:
                returned_id = str(entity_dict[ik]).strip()
                break

        returned_name = None
        for nk in ["name", "company_name", "companyname", "company", "title"]:
            if nk in entity_dict and entity_dict[nk]:
                returned_name = str(entity_dict[nk]).strip()
                break

        norm_sample_name = normalize_company_name(sample_name).lower() if sample_name else ""
        norm_returned_name = normalize_company_name(returned_name).lower() if returned_name else ""

        # Identity consistency evaluation
        names_consistent = bool(
            norm_sample_name and norm_returned_name and
            (norm_sample_name == norm_returned_name or norm_sample_name in norm_returned_name or norm_returned_name in norm_sample_name)
        )
        ids_match = bool(sample_id and returned_id and sample_id == returned_id)

        # Case A: Matching ID + Consistent Name
        if ids_match and names_consistent:
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.VERIFIED,
                template_url=candidate_pattern if is_template else None,
                sample_entity_id=sample_id,
                probe_url=probe_url,
                is_reusable_template=is_template,
                verified_payload=entity_dict,
                log_reason="MATCHING_ID_AND_CONSISTENT_NAME_VERIFIED",
            )

        # Case B: Matching ID + Conflicting Name
        if ids_match and not names_consistent and norm_returned_name:
            return DetailEndpointProbeResult(
                outcome=DetailVerificationOutcome.IDENTITY_CONFLICT,
                sample_entity_id=sample_id,
                probe_url=probe_url,
                is_reusable_template=False,
                log_reason=f"IDENTITY_CONFLICT: ID {sample_id} matched but name differed ('{sample_name}' vs '{returned_name}')",
            )

        # Case C & C2: Missing ID in Response
        if not returned_id and names_consistent:
            # Check for corroborating evidence (matching booth, hall, or contact fields)
            corroborating_match_count = 0
            for field_name in CORROBORATING_FIELDS:
                sample_val = str(sample_record.get(field_name, "")).strip().lower()
                returned_val = str(entity_dict.get(field_name, "")).strip().lower()
                if sample_val and returned_val and sample_val == returned_val:
                    corroborating_match_count += 1

            if corroborating_match_count >= 1:
                # Case C: Sufficient corroborating evidence -> Accepted for single entity only
                return DetailEndpointProbeResult(
                    outcome=DetailVerificationOutcome.SINGLE_ENTITY_MATCH,
                    sample_entity_id=sample_id,
                    probe_url=probe_url,
                    is_reusable_template=False,  # NOT reusable for batch extraction
                    verified_payload=entity_dict,
                    log_reason="MISSING_ID_CORROBORATED_BY_BUSINESS_FIELDS_SINGLE_ENTITY_ONLY",
                )
            else:
                # Case C2: Insufficient corroborating evidence -> Ambiguous, reject
                return DetailEndpointProbeResult(
                    outcome=DetailVerificationOutcome.UNRESOLVED_AMBIGUOUS,
                    sample_entity_id=sample_id,
                    probe_url=probe_url,
                    is_reusable_template=False,
                    log_reason="MISSING_ID_INSUFFICIENT_CORROBORATING_EVIDENCE_UNRESOLVED",
                )

        # Case D: Neither Matches
        return DetailEndpointProbeResult(
            outcome=DetailVerificationOutcome.REJECTED,
            sample_entity_id=sample_id,
            probe_url=probe_url,
            is_reusable_template=False,
            log_reason="NEITHER_ID_NOR_NAME_MATCHED",
        )
