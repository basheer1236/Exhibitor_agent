"""
Core contracts, evidence tiering, and disaggregated metric structures.
Provides field-level provenance while preserving 100% interoperability with ExhibitorRecord.
"""

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode
import uuid

from pydantic import BaseModel, Field, field_validator

from app.models.exhibitor import ExhibitorRecord

_SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "apikey", "api_key", "key",
    "secret", "auth", "authorization", "session", "session_id", "password", "passwd",
}


def sanitize_endpoint_url(url: Optional[str]) -> Optional[str]:
    """Strip userinfo and redact sensitive query parameters from endpoint URLs."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
        # Strip userinfo (user:pass@host -> host)
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = netloc.split("@", 1)[1]
        # Redact sensitive query parameters
        if parsed.query:
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            sanitized_pairs = [
                (k, "[REDACTED]" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
                for k, v in pairs
            ]
            new_query = urlencode(sanitized_pairs)
        else:
            new_query = ""
        return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, new_query, parsed.fragment))
    except Exception:
        return raw


class ProvenanceSummary(BaseModel):
    """Typed provenance summary for merged/reconciled candidates."""
    candidate_id: str
    source_url: str
    extraction_method: str
    container_tag: Optional[str] = None
    container_classes: list[str] = Field(default_factory=list)
    api_endpoint: Optional[str] = None
    is_verified_api: bool = False
    pagination_page: Optional[int] = None


class CandidateProvenance(BaseModel):
    """
    Candidate-level DOM & API provenance model attached to AdaptiveExhibitorRecord.
    Preserves full extraction context for deterministic classification without
    altering the 19-field ExhibitorRecord contract.
    """
    candidate_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    source_url: str
    extraction_method: str = "UNKNOWN"

    # DOM context (optional — None/[] for API records)
    container_tag: Optional[str] = None
    container_classes: list[str] = Field(default_factory=list)
    ancestor_classes: list[str] = Field(default_factory=list)
    ancestor_ids: list[str] = Field(default_factory=list)
    nearest_heading: Optional[str] = None
    surrounding_text: Optional[str] = None
    table_headers: list[str] = Field(default_factory=list)
    row_index: Optional[int] = None
    card_index: Optional[int] = None

    # Pagination & Modal context (optional)
    pagination_page: Optional[int] = None
    modal_parent_candidate_id: Optional[str] = None
    modal_context: Optional[str] = None

    # API context (optional — None/False for DOM records)
    api_endpoint: Optional[str] = None
    is_verified_api: bool = False

    # Merged provenance entries
    merged_from: list[ProvenanceSummary] = Field(default_factory=list)

    @field_validator("surrounding_text", "modal_context", mode="before")
    @classmethod
    def truncate_text_evidence(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        text = " ".join(str(v).split())
        if len(text) > 300:
            return text[:297] + "..."
        return text if text else None

    @field_validator("api_endpoint", mode="before")
    @classmethod
    def sanitize_api_url(cls, v: Optional[str]) -> Optional[str]:
        return sanitize_endpoint_url(v)

    def to_summary(self) -> ProvenanceSummary:
        return ProvenanceSummary(
            candidate_id=self.candidate_id,
            source_url=self.source_url,
            extraction_method=self.extraction_method,
            container_tag=self.container_tag,
            container_classes=list(self.container_classes),
            api_endpoint=self.api_endpoint,
            is_verified_api=self.is_verified_api,
            pagination_page=self.pagination_page,
        )


class EvidenceTier(str, Enum):
    """
    Qualitative tier indicating the structural authority of the extraction source.
    Decoupled from pseudo-probabilistic floating-point arithmetic.
    """
    TIER_1_VERIFIED_API = "VERIFIED_API"           # Direct JSON key from validated exhibitor API payload
    TIER_2_STRUCTURED_SCHEMA = "STRUCTURED_SCHEMA" # Schema.org / JSON-LD / Microdata extracted from DOM
    TIER_3_CONTAINER_DOM = "CONTAINER_DOM"         # Semantic card / modal element bounded by Lowest Common Ancestor
    TIER_4_HEURISTIC_REGEX = "HEURISTIC_REGEX"     # Unanchored body copy regex pattern
    TIER_0_UNAVAILABLE = "UNAVAILABLE"             # Value missing, unextracted, or failed validation


class FieldProvenance(BaseModel):
    """
    Provenance wrapper storing extraction authority, origin URL, extraction method,
    truncated snippet evidence, and UTC extraction timestamp.
    """
    value: Optional[Any] = None
    evidence_tier: EvidenceTier = EvidenceTier.TIER_0_UNAVAILABLE
    source_url: str
    extraction_method: str = "UNKNOWN"
    raw_snippet: Optional[str] = None
    extracted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("raw_snippet", mode="before")
    @classmethod
    def truncate_raw_snippet(cls, v: Optional[str]) -> Optional[str]:
        """
        Clarification 3: Truncate raw provenance snippets to maximum 200 characters
        instead of unnecessarily rejecting otherwise valid records.
        """
        if v is None:
            return None
        text = str(v).strip()
        if len(text) > 200:
            return text[:197] + "..."
        return text


class DisaggregatedMetrics(BaseModel):
    """
    Disaggregated metrics decoupling enumeration coverage, profile enrichment,
    field completeness, and official website verification.
    """
    enumeration_status: str  # "VERIFIED" or "UNESTABLISHED"
    expected_total: Optional[int] = None
    discovered_records: int = 0
    enumeration_coverage: Optional[float] = None  # None if expected_total is None or <= 0
    profile_enrichment_rate: float = 0.0
    field_completeness_rate: float = 0.0
    official_website_rate: float = 0.0

    @classmethod
    def calculate(
        cls,
        records: list[Any],
        expected_total: Optional[int] = None,
        verified_website_count: Optional[int] = None,
    ) -> "DisaggregatedMetrics":
        """
        Compute orthogonal metrics across dicts, AdaptiveExhibitorRecords, or ExhibitorRecords.
        Clarification 4: Official website verification rate counts strictly verified
        external websites, not simply populated website fields.
        Invariant: If expected_total is None or <= 0, enumeration_coverage is None.
        """
        discovered = len(records)
        
        # 1. Enumeration coverage
        if expected_total is not None and expected_total > 0:
            status = "VERIFIED"
            coverage: Optional[float] = round(min(1.0, discovered / expected_total), 4)
        else:
            status = "UNESTABLISHED"
            coverage = None

        if discovered == 0:
            return cls(
                enumeration_status=status,
                expected_total=expected_total,
                discovered_records=0,
                enumeration_coverage=coverage,
                profile_enrichment_rate=0.0,
                field_completeness_rate=0.0,
                official_website_rate=0.0,
            )

        # 2. Profile enrichment rate (records with detail_url or enriched sub-details)
        enriched_count = 0
        populated_field_count = 0
        total_evaluable_fields = discovered * 6  # core fields: name, website, booth, email, phone, description
        detected_valid_websites = 0

        for r in records:
            # Safe attribute/dict access
            if isinstance(r, dict):
                d_url = r.get("detail_url")
                web = r.get("website")
                desc = r.get("description")
                email = r.get("email")
                phone = r.get("phone")
                booth = r.get("booth")
                name = r.get("company_name", "")
            else:
                d_url = getattr(r, "detail_url", None)
                web = r.website.value if isinstance(getattr(r, "website", None), FieldProvenance) else getattr(r, "website", None)
                desc = r.description.value if isinstance(getattr(r, "description", None), FieldProvenance) else getattr(r, "description", None)
                email = r.email.value if isinstance(getattr(r, "email", None), FieldProvenance) else getattr(r, "email", None)
                phone = r.phone.value if isinstance(getattr(r, "phone", None), FieldProvenance) else getattr(r, "phone", None)
                booth = r.booth.value if isinstance(getattr(r, "booth", None), FieldProvenance) else getattr(r, "booth", None)
                name = r.company_name.value if isinstance(getattr(r, "company_name", None), FieldProvenance) else getattr(r, "company_name", "")

            if d_url or desc:
                enriched_count += 1

            if name:
                populated_field_count += 1
            if web:
                populated_field_count += 1
                if _is_non_trivial_external_domain(str(web)):
                    detected_valid_websites += 1
            if booth:
                populated_field_count += 1
            if email:
                populated_field_count += 1
            if phone:
                populated_field_count += 1
            if desc:
                populated_field_count += 1

        enrichment_rate = round(enriched_count / discovered, 4)
        completeness_rate = round(populated_field_count / total_evaluable_fields, 4)

        actual_verified = verified_website_count if verified_website_count is not None else detected_valid_websites
        website_rate = round(min(1.0, actual_verified / discovered), 4)

        return cls(
            enumeration_status=status,
            expected_total=expected_total,
            discovered_records=discovered,
            enumeration_coverage=coverage,
            profile_enrichment_rate=enrichment_rate,
            field_completeness_rate=completeness_rate,
            official_website_rate=website_rate,
        )


def _is_non_trivial_external_domain(url: str) -> bool:
    """Helper to ensure a website is an actual external company domain, not social or placeholder."""
    if not url or not isinstance(url, str):
        return False
    clean = url.strip().lower()
    if not clean.startswith(("http://", "https://")):
        return False
    try:
        host = urlparse(clean).netloc
        if not host or "." not in host:
            return False
        disallowed = {"facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "youtube.com"}
        return not any(d in host for d in disallowed)
    except Exception:
        return False


class AdaptiveExhibitorRecord(BaseModel):
    """
    Adaptive record container holding full field-level provenance while
    maintaining 100% interoperability with the legacy ExhibitorRecord.
    """
    exhibitor_id: Optional[str] = None
    company_name: FieldProvenance
    description: Optional[FieldProvenance] = None
    website: Optional[FieldProvenance] = None
    email: Optional[FieldProvenance] = None
    emails: list[str] = Field(default_factory=list)
    phone: Optional[FieldProvenance] = None
    phones: list[str] = Field(default_factory=list)
    address: Optional[FieldProvenance] = None
    country: Optional[FieldProvenance] = None
    city: Optional[FieldProvenance] = None
    state: Optional[FieldProvenance] = None
    booth: Optional[FieldProvenance] = None
    hall: Optional[FieldProvenance] = None
    category: list[str] = Field(default_factory=list)
    products: list[str] = Field(default_factory=list)
    detail_url: Optional[str] = None
    source_url: str
    provenance_context: Optional[CandidateProvenance] = None

    def to_legacy_record(self) -> ExhibitorRecord:
        """
        Clarification 1: Unwraps FieldProvenance into scalar values conforming to ExhibitorRecord.
        The mapped float is strictly for backward-compatibility with legacy serializers
        and MUST NOT be treated as a calibrated statistical probability.
        """
        tier_to_legacy_float = {
            EvidenceTier.TIER_1_VERIFIED_API: 1.0,
            EvidenceTier.TIER_2_STRUCTURED_SCHEMA: 0.95,
            EvidenceTier.TIER_3_CONTAINER_DOM: 0.85,
            EvidenceTier.TIER_4_HEURISTIC_REGEX: 0.60,
            EvidenceTier.TIER_0_UNAVAILABLE: 0.0,
        }
        legacy_confidence = tier_to_legacy_float.get(self.company_name.evidence_tier, 0.5)

        return ExhibitorRecord(
            exhibitor_id=self.exhibitor_id,
            company_name=str(self.company_name.value or "").strip(),
            description=str(self.description.value).strip() if self.description and self.description.value else None,
            website=str(self.website.value).strip() if self.website and self.website.value else None,
            email=str(self.email.value).strip() if self.email and self.email.value else None,
            emails=self.emails,
            phone=str(self.phone.value).strip() if self.phone and self.phone.value else None,
            phones=self.phones,
            address=str(self.address.value).strip() if self.address and self.address.value else None,
            country=str(self.country.value).strip() if self.country and self.country.value else None,
            city=str(self.city.value).strip() if self.city and self.city.value else None,
            state=str(self.state.value).strip() if self.state and self.state.value else None,
            booth=str(self.booth.value).strip() if self.booth and self.booth.value else None,
            hall=str(self.hall.value).strip() if self.hall and self.hall.value else None,
            category=self.category,
            products=self.products,
            detail_url=self.detail_url,
            source_url=self.source_url,
            confidence=legacy_confidence,
        )
