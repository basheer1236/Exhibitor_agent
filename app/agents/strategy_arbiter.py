"""
app/agents/strategy_arbiter.py
Milestone 4.4 - Unified Strategy Arbiter

Determines the necessity and scope of browser escalation based on:
1. Expected exhibitor total vs extracted unique records (enumeration coverage).
2. Field completeness of extracted records.
3. Dynamic SPA and modal evidence in static content.
4. Remaining Data Track and Asset Track budgets.
"""

from enum import Enum
from typing import Optional, Dict, Any, Tuple
from dataclasses import dataclass, field


class ArbitrationDecision(str, Enum):
    """Deterministic decisions produced by StrategyArbiter."""
    STATIC_SUFFICIENT = "STATIC_SUFFICIENT"
    API_DISCOVERY_REQUIRED = "API_DISCOVERY_REQUIRED"
    API_PAGINATION_REQUIRED = "API_PAGINATION_REQUIRED"
    BROWSER_ENUMERATION_REQUIRED = "BROWSER_ENUMERATION_REQUIRED"
    BROWSER_MODAL_ENRICHMENT_REQUIRED = "BROWSER_MODAL_ENRICHMENT_REQUIRED"
    BROWSER_BUDGET_EXHAUSTED = "BROWSER_BUDGET_EXHAUSTED"
    RECONCILIATION_READY = "RECONCILIATION_READY"


@dataclass
class ArbiterConfig:
    """Centralized configuration thresholds for StrategyArbiter."""
    # Minimum coverage required before considering enumeration complete (85%)
    min_enumeration_coverage: float = 0.85
    # Minimum expected records to consider expected_total valid
    min_expected_records: int = 1
    # Minimum field completeness required before skipping modal enrichment (60%)
    min_field_completeness: float = 0.60
    # Threshold for sparse records when expected total is unknown
    sparse_record_threshold: int = 5
    # Minimum remaining data requests needed to justify browser launch
    min_requests_for_browser: int = 2
    # Minimum remaining asset byte budget needed to justify browser launch (50 KB)
    min_asset_bytes_for_browser: int = 50 * 1024


class StrategyArbiter:
    """
    Evaluates extraction state and determines next optimal phase.
    Follows deterministic decision rules:
    1. Complete static extraction first.
    2. Complete verified API discovery & pagination next.
    3. If coverage is sufficient and fields are complete, skip browser.
    4. If coverage is high but field completeness is poor and modal triggers exist, trigger modal enrichment.
    5. If coverage is low and concrete dynamic evidence exists, trigger browser enumeration.
    6. If budget is exhausted, stop escalation.
    """

    def __init__(self, config: Optional[ArbiterConfig] = None):
        self.config = config or ArbiterConfig()

    def calculate_field_completeness(self, records: list) -> float:
        """
        Calculates average completeness across key exhibitor fields:
        (company_name, website, email, phone, booth, description)
        """
        if not records:
            return 0.0

        key_fields = ["company_name", "website", "email", "phone", "booth", "description"]
        total_fields = len(records) * len(key_fields)
        filled_fields = 0

        for r in records:
            # Check attribute or dict key
            for kf in key_fields:
                val = getattr(r, kf, None)
                if val is None and isinstance(r, dict):
                    val = r.get(kf)
                if val and str(val).strip():
                    filled_fields += 1

        return round(filled_fields / total_fields, 4) if total_fields > 0 else 0.0

    def evaluate(
        self,
        current_phase: str,
        records: list,
        expected_total: Optional[int] = None,
        has_api_candidates: bool = False,
        api_pagination_pending: bool = False,
        has_dynamic_evidence: bool = False,
        has_modal_evidence: bool = False,
        remaining_requests: int = 10,
        remaining_asset_bytes: int = 10 * 1024 * 1024,
        is_budget_exhausted: bool = False,
        feedback_analysis: Optional[Any] = None,
    ) -> Tuple[ArbitrationDecision, str]:
        """
        Evaluates current state and returns (decision, reason).
        """
        record_count = len(records)

        # 0. Extraction quality feedback evaluation
        if feedback_analysis is not None:
            from app.extraction.feedback import FeedbackEscalation
            if getattr(feedback_analysis, "escalation", None) == FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION:
                return (
                    ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED,
                    f"Feedback Engine Escalation: {feedback_analysis.reason}"
                )
            elif getattr(feedback_analysis, "escalation", None) == FeedbackEscalation.ESCALATE_TO_MODAL_ENRICHMENT:
                return (
                    ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED,
                    f"Feedback Engine Escalation: {feedback_analysis.reason}"
                )

        # 1. Budget exhaustion check
        if is_budget_exhausted or remaining_requests < self.config.min_requests_for_browser:
            return (
                ArbitrationDecision.BROWSER_BUDGET_EXHAUSTED,
                f"Data track budget exhausted or insufficient requests remaining ({remaining_requests})."
            )

        if remaining_asset_bytes < self.config.min_asset_bytes_for_browser:
            return (
                ArbitrationDecision.BROWSER_BUDGET_EXHAUSTED,
                f"Asset track budget exhausted or insufficient asset bytes remaining ({remaining_asset_bytes})."
            )

        # 2. Phase 1 evaluation (Static DOM completed)
        if current_phase == "STATIC":
            if has_api_candidates:
                return (
                    ArbitrationDecision.API_DISCOVERY_REQUIRED,
                    "Static phase completed; verified API candidates available for discovery."
                )
            if api_pagination_pending:
                return (
                    ArbitrationDecision.API_PAGINATION_REQUIRED,
                    "Static phase completed; verified API pagination is pending."
                )

        # 3. Phase 2 evaluation (API completed)
        if current_phase == "API":
            if api_pagination_pending:
                return (
                    ArbitrationDecision.API_PAGINATION_REQUIRED,
                    "API pagination still has pending pages within budget."
                )

        # 4. Coverage calculation
        coverage: Optional[float] = None
        if expected_total is not None and expected_total >= self.config.min_expected_records:
            coverage = record_count / expected_total

        completeness = self.calculate_field_completeness(records)

        # 5. Check if coverage is known and sufficient
        if coverage is not None:
            if coverage >= self.config.min_enumeration_coverage:
                # High coverage: check if modal enrichment is needed
                if completeness < self.config.min_field_completeness and has_modal_evidence:
                    return (
                        ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED,
                        f"High enumeration coverage ({coverage:.1%}) but poor field completeness "
                        f"({completeness:.1%}) with modal evidence detected."
                    )
                return (
                    ArbitrationDecision.RECONCILIATION_READY,
                    f"Enumeration coverage satisfied ({coverage:.1%} >= {self.config.min_enumeration_coverage:.1%}) "
                    f"with adequate field completeness ({completeness:.1%})."
                )
            else:
                # Low coverage with known total
                if has_dynamic_evidence or has_modal_evidence or record_count == 0:
                    return (
                        ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED,
                        f"Low enumeration coverage ({coverage:.1%} < {self.config.min_enumeration_coverage:.1%}) "
                        f"with dynamic SPA or modal evidence detected ({record_count}/{expected_total} records)."
                    )
                else:
                    return (
                        ArbitrationDecision.RECONCILIATION_READY,
                        f"Low enumeration coverage ({coverage:.1%}) but no dynamic/browser evidence found."
                    )

        # 6. Unknown expected total
        if record_count == 0:
            if has_dynamic_evidence or has_modal_evidence:
                return (
                    ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED,
                    "Deterministic extraction yielded 0 records and JS evidence was detected."
                )
            return (
                ArbitrationDecision.RECONCILIATION_READY,
                "Zero records extracted and no dynamic evidence found to justify browser launch."
            )

        if record_count < self.config.sparse_record_threshold:
            if has_dynamic_evidence:
                return (
                    ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED,
                    f"Sparse records ({record_count} < {self.config.sparse_record_threshold}) "
                    f"and dynamic SPA evidence detected."
                )

        # Records are non-sparse; check if modal enrichment is warranted
        if completeness < self.config.min_field_completeness and has_modal_evidence:
            return (
                ArbitrationDecision.BROWSER_MODAL_ENRICHMENT_REQUIRED,
                f"Sufficient records ({record_count}) but low completeness ({completeness:.1%}) "
                f"with modal evidence detected."
            )

        return (
            ArbitrationDecision.RECONCILIATION_READY,
            f"Extracted {record_count} records with {completeness:.1%} completeness without requiring browser."
        )
