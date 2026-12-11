"""
Extraction Quality Feedback Loop for Universal Exhibitor Scraper.

Analyzes candidate extraction batches to make deterministic escalation decisions:
- Case A: 0 candidates + dynamic SPA/JS markers -> Escalate to Browser Enumeration.
- Case B: Candidates are 100% sponsors, partners, navigation, or event cards -> Reject false cluster and escalate to Browser.
- Case C: Valid company names without booth/details -> Escalate to Modal / Interactive Detail Exploration.
- Case D: Valid exhibitors with missing optional fields -> Preserve genuine records, report completeness.
- Case E: All supported strategies exhausted -> Stop with deterministic failure diagnostics.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from app.quality.classifier import (
    ClassificationResult,
    ExhibitorClassification,
    classify_exhibitor_candidate,
)
from app.core.diagnostics import FailureCategory, ExecutionStatus


class FeedbackEscalation(str, Enum):
    PROCEED_TO_RECONCILIATION = "PROCEED_TO_RECONCILIATION"
    ESCALATE_TO_BROWSER_ENUMERATION = "ESCALATE_TO_BROWSER_ENUMERATION"
    ESCALATE_TO_MODAL_ENRICHMENT = "ESCALATE_TO_MODAL_ENRICHMENT"
    TERMINATE_WITH_FAILURE = "TERMINATE_WITH_FAILURE"


@dataclass
class FeedbackAnalysisResult:
    """Detailed summary of batch extraction feedback."""
    escalation: FeedbackEscalation
    reason: str
    total_candidates: int
    verified_exhibitors: int
    likely_exhibitors: int
    unverified_companies: int
    sponsors_detected: int
    speakers_detected: int
    navigation_or_metadata: int
    genuine_ratio: float
    field_completeness: float
    failure_category: Optional[FailureCategory] = None
    classified_records: List[ClassificationResult] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "escalation": self.escalation.value,
            "reason": self.reason,
            "total_candidates": self.total_candidates,
            "verified_exhibitors": self.verified_exhibitors,
            "likely_exhibitors": self.likely_exhibitors,
            "unverified_companies": self.unverified_companies,
            "sponsors_detected": self.sponsors_detected,
            "speakers_detected": self.speakers_detected,
            "navigation_or_metadata": self.navigation_or_metadata,
            "genuine_ratio": round(self.genuine_ratio, 3),
            "field_completeness": round(self.field_completeness, 3),
            "failure_category": self.failure_category.value if self.failure_category else None,
        }


def evaluate_batch_feedback(
    candidates: List[Any],
    has_dynamic_evidence: bool = False,
    has_modal_evidence: bool = False,
    has_browser_executed: bool = False,
    expected_total: Optional[int] = None,
) -> FeedbackAnalysisResult:
    """
    Evaluates an extracted candidate batch and determines whether to accept, escalate, or terminate.
    """
    total = len(candidates)

    # -------------------------------------------------------------------------
    # Case A: 0 candidates extracted
    # -------------------------------------------------------------------------
    if total == 0:
        if not has_browser_executed and has_dynamic_evidence:
            return FeedbackAnalysisResult(
                escalation=FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION,
                reason="Case A: 0 candidates extracted via static analysis, but dynamic SPA / JS evidence detected.",
                total_candidates=0,
                verified_exhibitors=0,
                likely_exhibitors=0,
                unverified_companies=0,
                sponsors_detected=0,
                speakers_detected=0,
                navigation_or_metadata=0,
                genuine_ratio=0.0,
                field_completeness=0.0,
                failure_category=FailureCategory.DYNAMIC_CONTENT_NOT_LOADED,
            )
        return FeedbackAnalysisResult(
            escalation=FeedbackEscalation.TERMINATE_WITH_FAILURE,
            reason="Case E: 0 candidates extracted and no unexecuted browser/dynamic recovery strategies remain.",
            total_candidates=0,
            verified_exhibitors=0,
            likely_exhibitors=0,
            unverified_companies=0,
            sponsors_detected=0,
            speakers_detected=0,
            navigation_or_metadata=0,
            genuine_ratio=0.0,
            field_completeness=0.0,
            failure_category=FailureCategory.CANDIDATE_EXTRACTION_FAILURE,
        )

    # Classify each candidate deterministically
    classified: List[ClassificationResult] = []
    verified_cnt = 0
    likely_cnt = 0
    unverified_cnt = 0
    sponsor_cnt = 0
    speaker_cnt = 0
    nav_or_meta_cnt = 0
    total_fields_filled = 0
    total_fields_possible = total * 5  # name, booth, hall, website, detail_url

    for cand in candidates:
        name = getattr(cand, "company_name", None) or getattr(cand, "name", "")
        booth = getattr(cand, "booth", None)
        hall = getattr(cand, "hall", None)
        website = getattr(cand, "website", None)
        detail_url = getattr(cand, "detail_url", None)
        category = getattr(cand, "category", None)
        source_url = getattr(cand, "source_url", "") or ""

        # Completeness accounting
        if name:
            total_fields_filled += 1
        if booth:
            total_fields_filled += 1
        if hall:
            total_fields_filled += 1
        if website:
            total_fields_filled += 1
        if detail_url:
            total_fields_filled += 1

        cls_res = classify_exhibitor_candidate(
            name=name,
            source_url=source_url,
            booth=booth,
            hall=hall,
            website=website,
            detail_url=detail_url,
            category=category if isinstance(category, list) else None,
        )
        classified.append(cls_res)

        if cls_res.classification == ExhibitorClassification.VERIFIED_EXHIBITOR:
            verified_cnt += 1
        elif cls_res.classification == ExhibitorClassification.LIKELY_EXHIBITOR:
            likely_cnt += 1
        elif cls_res.classification == ExhibitorClassification.UNVERIFIED_COMPANY:
            unverified_cnt += 1
        elif cls_res.classification in {
            ExhibitorClassification.SPONSOR,
            ExhibitorClassification.MEDIA_PARTNER,
            ExhibitorClassification.INDUSTRY_PARTNER,
        }:
            sponsor_cnt += 1
        elif cls_res.classification == ExhibitorClassification.SPEAKER:
            speaker_cnt += 1
        elif cls_res.classification in {
            ExhibitorClassification.NAVIGATION_ELEMENT,
            ExhibitorClassification.PAGE_METADATA,
            ExhibitorClassification.ADVERTISEMENT,
            ExhibitorClassification.INVALID_RECORD,
        }:
            nav_or_meta_cnt += 1

    genuine_count = verified_cnt + likely_cnt
    genuine_ratio = genuine_count / total if total > 0 else 0.0
    field_completeness = total_fields_filled / total_fields_possible if total_fields_possible > 0 else 0.0

    # -------------------------------------------------------------------------
    # Case B: False cluster detected (candidates are 100% sponsors, nav, or events)
    # -------------------------------------------------------------------------
    if genuine_count == 0 and (sponsor_cnt + nav_or_meta_cnt + speaker_cnt) == total:
        if not has_browser_executed:
            return FeedbackAnalysisResult(
                escalation=FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION,
                reason="Case B: Extracted elements are 100% sponsors, navigation, or non-exhibitor cards. Rejecting false cluster and escalating to Browser.",
                total_candidates=total,
                verified_exhibitors=verified_cnt,
                likely_exhibitors=likely_cnt,
                unverified_companies=unverified_cnt,
                sponsors_detected=sponsor_cnt,
                speakers_detected=speaker_cnt,
                navigation_or_metadata=nav_or_meta_cnt,
                genuine_ratio=0.0,
                field_completeness=field_completeness,
                failure_category=FailureCategory.INCORRECT_CANDIDATE_CLASSIFICATION,
                classified_records=classified,
            )
        return FeedbackAnalysisResult(
            escalation=FeedbackEscalation.TERMINATE_WITH_FAILURE,
            reason="Case E: All extracted elements were identified as non-exhibitors (sponsors, navigation, or events) and browser exploration has finished.",
            total_candidates=total,
            verified_exhibitors=verified_cnt,
            likely_exhibitors=likely_cnt,
            unverified_companies=unverified_cnt,
            sponsors_detected=sponsor_cnt,
            speakers_detected=speaker_cnt,
            navigation_or_metadata=nav_or_meta_cnt,
            genuine_ratio=0.0,
            field_completeness=field_completeness,
            failure_category=FailureCategory.ALL_CANDIDATES_REJECTED,
            classified_records=classified,
        )

    # -------------------------------------------------------------------------
    # Case C: Names extracted without booth/details + modal evidence detected
    # -------------------------------------------------------------------------
    has_booth_or_hall = any(c.evidence.has_booth or c.evidence.has_hall for c in classified)
    if not has_booth_or_hall and has_modal_evidence and not has_browser_executed:
        return FeedbackAnalysisResult(
            escalation=FeedbackEscalation.ESCALATE_TO_MODAL_ENRICHMENT,
            reason="Case C: Company names extracted without booth or hall metadata, while modal detail elements were detected.",
            total_candidates=total,
            verified_exhibitors=verified_cnt,
            likely_exhibitors=likely_cnt,
            unverified_companies=unverified_cnt,
            sponsors_detected=sponsor_cnt,
            speakers_detected=speaker_cnt,
            navigation_or_metadata=nav_or_meta_cnt,
            genuine_ratio=genuine_ratio,
            field_completeness=field_completeness,
            classified_records=classified,
        )

    # -------------------------------------------------------------------------
    # Case B.2: Uncorroborated low-confidence image fragments (e.g. img alt logos)
    # -------------------------------------------------------------------------
    all_uncorroborated_alt = (
        genuine_count == 0
        and all(getattr(cand, "confidence", 1.0) is not None and getattr(cand, "confidence", 1.0) <= 0.20 for cand in candidates)
        and not any(c.evidence.has_booth or c.evidence.has_hall or c.evidence.has_website for c in classified)
    )
    if all_uncorroborated_alt:
        if not has_browser_executed:
            return FeedbackAnalysisResult(
                escalation=FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION,
                reason="Case B: Extracted elements contain 0 verified exhibitors and consist solely of low-confidence image attributes without directory metadata. Escalating to Browser.",
                total_candidates=total,
                verified_exhibitors=verified_cnt,
                likely_exhibitors=likely_cnt,
                unverified_companies=unverified_cnt,
                sponsors_detected=sponsor_cnt,
                speakers_detected=speaker_cnt,
                navigation_or_metadata=nav_or_meta_cnt,
                genuine_ratio=0.0,
                field_completeness=field_completeness,
                failure_category=FailureCategory.INCORRECT_CANDIDATE_CLASSIFICATION,
                classified_records=classified,
            )
        return FeedbackAnalysisResult(
            escalation=FeedbackEscalation.TERMINATE_WITH_FAILURE,
            reason="Case E: All extracted elements were unverified image logos or metadata without directory structure, and browser exploration has finished.",
            total_candidates=total,
            verified_exhibitors=verified_cnt,
            likely_exhibitors=likely_cnt,
            unverified_companies=unverified_cnt,
            sponsors_detected=sponsor_cnt,
            speakers_detected=speaker_cnt,
            navigation_or_metadata=nav_or_meta_cnt,
            genuine_ratio=0.0,
            field_completeness=field_completeness,
            failure_category=FailureCategory.ALL_CANDIDATES_REJECTED,
            classified_records=classified,
        )
        return FeedbackAnalysisResult(
            escalation=FeedbackEscalation.ESCALATE_TO_MODAL_ENRICHMENT,
            reason="Case C: Company names extracted without booth or hall metadata, while modal detail elements were detected.",
            total_candidates=total,
            verified_exhibitors=verified_cnt,
            likely_exhibitors=likely_cnt,
            unverified_companies=unverified_cnt,
            sponsors_detected=sponsor_cnt,
            speakers_detected=speaker_cnt,
            navigation_or_metadata=nav_or_meta_cnt,
            genuine_ratio=genuine_ratio,
            field_completeness=field_completeness,
            classified_records=classified,
        )

    # -------------------------------------------------------------------------
    # Case D: Valid exhibitors with missing optional fields -> Accept & proceed
    # -------------------------------------------------------------------------
    return FeedbackAnalysisResult(
        escalation=FeedbackEscalation.PROCEED_TO_RECONCILIATION,
        reason=f"Case D: Extracted {genuine_count} genuine exhibitors ({genuine_ratio:.1%}) with {field_completeness:.1%} completeness. Ready for reconciliation.",
        total_candidates=total,
        verified_exhibitors=verified_cnt,
        likely_exhibitors=likely_cnt,
        unverified_companies=unverified_cnt,
        sponsors_detected=sponsor_cnt,
        speakers_detected=speaker_cnt,
        navigation_or_metadata=nav_or_meta_cnt,
        genuine_ratio=genuine_ratio,
        field_completeness=field_completeness,
        classified_records=classified,
    )
