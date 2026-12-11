"""
Centralized Diagnostic and Failure Classification Engine for Universal Exhibitor Scraper.

Standardizes pipeline stage execution events, failure classifications, and user-facing explanations.
Provides complete observability into:
- Pipeline stage status (SUCCESS, PARTIAL_SUCCESS, FAILED, SKIPPED, BLOCKED)
- 17 Standardized Failure Categories across the complete extraction lifecycle
- Stage-by-stage timing, evidence, and retry eligibility
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import time
from typing import Any, Dict, List, Optional


class ExecutionStatus(str, Enum):
    SUCCESS = "SUCCESS"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    BLOCKED = "BLOCKED"


class FailureCategory(str, Enum):
    # 1. URL validation and preflight checks
    URL_VALIDATION_FAILURE = "URL_VALIDATION_FAILURE"
    # 2. DNS resolution and website accessibility
    DNS_OR_CONNECTION_FAILURE = "DNS_OR_CONNECTION_FAILURE"
    # 2b. HTTP 401/403/429 or CAPTCHA/bot access restriction
    ACCESS_RESTRICTED = "ACCESS_RESTRICTED"
    # 3. HTTP request and response
    HTTP_FAILURE = "HTTP_FAILURE"
    # 4. Response content unusable or empty
    EMPTY_OR_UNUSABLE_RESPONSE = "EMPTY_OR_UNUSABLE_RESPONSE"
    # 5. Non-directory page (event homepage, conference agenda, etc.)
    NO_EXHIBITOR_DIRECTORY_DETECTED = "NO_EXHIBITOR_DIRECTORY_DETECTED"
    # 6. Directory layout unknown or unstructured
    DIRECTORY_STRUCTURE_NOT_RECOGNIZED = "DIRECTORY_STRUCTURE_NOT_RECOGNIZED"
    # 7. JavaScript / SPA shell not hydrated
    DYNAMIC_CONTENT_NOT_LOADED = "DYNAMIC_CONTENT_NOT_LOADED"
    # 8. API endpoints not found or schema unparseable
    API_DISCOVERY_FAILURE = "API_DISCOVERY_FAILURE"
    # 9. Playwright browser crash or render timeout
    BROWSER_RENDERING_FAILURE = "BROWSER_RENDERING_FAILURE"
    # 10. Interactive clicks, modals, or tab interactions failed
    INTERACTIVE_EXPLORATION_FAILURE = "INTERACTIVE_EXPLORATION_FAILURE"
    # 11. Pagination stopped prematurely or loop detected
    PAGINATION_INCOMPLETE = "PAGINATION_INCOMPLETE"
    # 12. Candidate extraction failed from DOM/API
    CANDIDATE_EXTRACTION_FAILURE = "CANDIDATE_EXTRACTION_FAILURE"
    # 13. Extracted elements were not genuine exhibitors (sponsors, nav, events)
    INCORRECT_CANDIDATE_CLASSIFICATION = "INCORRECT_CANDIDATE_CLASSIFICATION"
    # 14. All extracted candidates failed validation/classification
    ALL_CANDIDATES_REJECTED = "ALL_CANDIDATES_REJECTED"
    # 15. Ambiguous classification below threshold
    CLASSIFICATION_UNCERTAINTY = "CLASSIFICATION_UNCERTAINTY"
    # 16. Database write / connection failure
    PERSISTENCE_FAILURE = "PERSISTENCE_FAILURE"
    # 17. Excel workbook export failure
    EXPORT_FAILURE = "EXPORT_FAILURE"


@dataclass
class StageDiagnosticEvent:
    """Detailed record of a single pipeline stage execution."""
    stage_name: str
    status: ExecutionStatus
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    duration_seconds: float = 0.0
    failure_category: Optional[FailureCategory] = None
    user_message: str = ""
    technical_details: Optional[str] = None
    retry_eligible: bool = False
    attempt_number: int = 1
    extracted_count: int = 0
    verified_count: int = 0
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "status": self.status.value,
            "timestamp": self.timestamp,
            "duration_seconds": round(self.duration_seconds, 4),
            "failure_category": self.failure_category.value if self.failure_category else None,
            "user_message": self.user_message,
            "technical_details": self.technical_details,
            "retry_eligible": self.retry_eligible,
            "attempt_number": self.attempt_number,
            "extracted_count": self.extracted_count,
            "verified_count": self.verified_count,
            "evidence": self.evidence,
        }


class StageDiagnosticCollector:
    """Collects and aggregates diagnostics across all stages of a scrape job."""

    def __init__(self, job_id: str, source_url: str):
        self.job_id = job_id
        self.source_url = source_url
        self.events: List[StageDiagnosticEvent] = []
        self._stage_starts: Dict[str, float] = {}

    def start_stage(self, stage_name: str) -> None:
        """Records stage start time."""
        self._stage_starts[stage_name] = time.monotonic()

    def record_stage(
        self,
        stage_name: str,
        status: ExecutionStatus,
        failure_category: Optional[FailureCategory] = None,
        user_message: str = "",
        technical_details: Optional[str] = None,
        retry_eligible: bool = False,
        attempt_number: int = 1,
        extracted_count: int = 0,
        verified_count: int = 0,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> StageDiagnosticEvent:
        """Records completion or failure of a pipeline stage."""
        start_time = self._stage_starts.pop(stage_name, time.monotonic())
        duration = time.monotonic() - start_time

        event = StageDiagnosticEvent(
            stage_name=stage_name,
            status=status,
            duration_seconds=duration,
            failure_category=failure_category,
            user_message=user_message,
            technical_details=technical_details,
            retry_eligible=retry_eligible,
            attempt_number=attempt_number,
            extracted_count=extracted_count,
            verified_count=verified_count,
            evidence=evidence or {},
        )
        self.events.append(event)
        return event

    def get_summary(self) -> Dict[str, Any]:
        """Provides an aggregated diagnostic summary for storage and dashboard display."""
        total_extracted = sum(e.extracted_count for e in self.events)
        total_verified = sum(e.verified_count for e in self.events)
        failures = [e for e in self.events if e.status in {ExecutionStatus.FAILED, ExecutionStatus.BLOCKED}]
        
        primary_failure = failures[-1] if failures else None

        return {
            "job_id": self.job_id,
            "source_url": self.source_url,
            "total_stages_recorded": len(self.events),
            "total_extracted": total_extracted,
            "total_verified": total_verified,
            "has_failures": len(failures) > 0,
            "primary_failure_category": primary_failure.failure_category.value if primary_failure and primary_failure.failure_category else None,
            "primary_user_message": primary_failure.user_message if primary_failure else "All stages completed successfully.",
            "events": [e.to_dict() for e in self.events],
        }
