"""
Unit and Integration Tests for Deterministic Classifier, Diagnostics Engine, and Extraction Feedback Loop.

Validates:
1. Multi-factor deterministic entity & role classification (Sponsors, Navigation, Events, Speakers vs Verified Exhibitors).
2. Diagnostic collection and classification across the 17 standardized failure categories.
3. Feedback loop escalation for Cases A, B, C, D, and E.
4. StrategyArbiter responsiveness to extraction feedback.
"""

import pytest
from app.quality.classifier import (
    EntityType,
    EventRole,
    ExhibitorClassification,
    classify_exhibitor_candidate,
)
from app.core.diagnostics import (
    ExecutionStatus,
    FailureCategory,
    StageDiagnosticEvent,
    StageDiagnosticCollector,
)
from app.extraction.feedback import (
    FeedbackEscalation,
    evaluate_batch_feedback,
)
from app.models.exhibitor import ExhibitorRecord
from app.agents.strategy_arbiter import StrategyArbiter, ArbiterConfig, ArbitrationDecision


class TestDeterministicClassifier:
    """Tests for app/quality/classifier.py"""

    def test_verified_exhibitor_with_booth_and_legal_suffix(self):
        res = classify_exhibitor_candidate(
            name="Siemens Industrial Automation Ltd.",
            source_url="https://tradeshow.org/directory",
            booth="Hall 3 - Stand 304",
            hall="Hall 3",
            website="https://siemens.com",
            detail_url="https://tradeshow.org/exhibitor/siemens",
        )
        assert res.entity_type == EntityType.COMPANY
        assert res.event_role == EventRole.EXHIBITOR
        assert res.classification == ExhibitorClassification.VERIFIED_EXHIBITOR
        assert res.confidence >= 0.8
        assert res.is_genuine_exhibitor is True
        assert res.action == "KEEP"

    def test_sponsor_identification_and_rejection(self):
        # Platinum sponsor card without stand/booth
        res = classify_exhibitor_candidate(
            name="Apex Global Media",
            source_url="https://tradeshow.org/sponsors",
            container_classes=["sponsor-card", "platinum-sponsor"],
            surrounding_text="Our generous platinum sponsor",
        )
        assert res.event_role == EventRole.SPONSOR
        assert res.classification == ExhibitorClassification.SPONSOR
        assert res.is_genuine_exhibitor is False
        assert res.action == "REJECT"

    def test_exhibiting_sponsor_retention(self):
        # A sponsor that also has a dedicated exhibition booth should be preserved
        res = classify_exhibitor_candidate(
            name="ABB Power Systems Pvt. Ltd.",
            source_url="https://tradeshow.org/directory",
            booth="Stand B-12",
            container_classes=["sponsor-logo", "exhibitor-item"],
            surrounding_text="Gold Sponsor & Exhibitor",
        )
        assert res.entity_type == EntityType.COMPANY
        assert res.event_role == EventRole.EXHIBITOR
        assert res.classification in {ExhibitorClassification.VERIFIED_EXHIBITOR, ExhibitorClassification.LIKELY_EXHIBITOR}
        assert res.is_genuine_exhibitor is True
        assert res.action == "KEEP"

    def test_co_located_expo_or_event_rejection(self):
        # Like the Convergence India bug: event names scraped as companies
        res = classify_exhibitor_candidate(
            name="FinTech India Expo 2026",
            source_url="https://convergenceindia.org",
            container_classes=["event-banner", "colocated-expo"],
        )
        assert res.entity_type == EntityType.EVENT
        assert res.is_genuine_exhibitor is False
        assert res.action == "REJECT"

    def test_image_slug_and_summit_rejection(self):
        # Entrepreneur India issue: raw lowercase image alt slugs without directory structure
        res_slug = classify_exhibitor_candidate(
            name="globus",
            source_url="https://www.entrepreneurindia.com/techshow/exhibitors.php#",
        )
        assert res_slug.action == "REJECT"
        assert res_slug.is_genuine_exhibitor is False

        # Summit title in header
        res_summit = classify_exhibitor_candidate(
            name="Tech Summit",
            source_url="https://www.entrepreneurindia.com/techshow/exhibitors.php#",
        )
        assert res_summit.action == "REJECT"
        assert res_summit.is_genuine_exhibitor is False

    def test_speaker_identification(self):
        res = classify_exhibitor_candidate(
            name="Dr. Rajesh Sharma",
            source_url="https://tradeshow.org/speakers",
            surrounding_text="Keynote Speaker and Chief Guest",
        )
        assert res.entity_type == EntityType.PERSON
        assert res.event_role == EventRole.SPEAKER
        assert res.is_genuine_exhibitor is False
        assert res.action == "REJECT"

    def test_navigation_link_rejection(self):
        res = classify_exhibitor_candidate(
            name="Floor Plan & Venue Map",
            source_url="https://tradeshow.org",
            container_classes=["nav-link", "header-menu"],
        )
        assert res.is_genuine_exhibitor is False
        assert res.classification == ExhibitorClassification.NAVIGATION_ELEMENT
        assert res.action == "REJECT"


class TestDiagnosticsCollector:
    """Tests for app/core/diagnostics.py"""

    def test_collector_records_stage_events_and_summary(self):
        collector = StageDiagnosticCollector(job_id="test-job-123", source_url="https://example.com")
        
        collector.start_stage("STATIC_FETCH")
        collector.record_stage(
            stage_name="STATIC_FETCH",
            status=ExecutionStatus.SUCCESS,
            extracted_count=0,
            user_message="Initial HTML retrieved successfully.",
        )

        collector.start_stage("CANDIDATE_EXTRACTION")
        collector.record_stage(
            stage_name="CANDIDATE_EXTRACTION",
            status=ExecutionStatus.FAILED,
            failure_category=FailureCategory.DYNAMIC_CONTENT_NOT_LOADED,
            user_message="No exhibitor cards found in static HTML; JavaScript hydration required.",
            retry_eligible=True,
        )

        summary = collector.get_summary()
        assert summary["job_id"] == "test-job-123"
        assert summary["total_stages_recorded"] == 2
        assert summary["has_failures"] is True
        assert summary["primary_failure_category"] == FailureCategory.DYNAMIC_CONTENT_NOT_LOADED.value
        assert "JavaScript hydration required" in summary["primary_user_message"]


class TestExtractionFeedbackLoop:
    """Tests for app/extraction/feedback.py (Cases A through E)"""

    def test_case_a_zero_candidates_with_dynamic_evidence(self):
        res = evaluate_batch_feedback(
            candidates=[],
            has_dynamic_evidence=True,
            has_browser_executed=False,
        )
        assert res.escalation == FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION
        assert res.failure_category == FailureCategory.DYNAMIC_CONTENT_NOT_LOADED

    def test_case_b_false_cluster_sponsors_and_events(self):
        # Mock 8 false records (like Convergence India co-located expos)
        fake_records = [
            ExhibitorRecord(company_name=f"Expo Zone {i} Event", source_url="https://example.com")
            for i in range(1, 9)
        ]
        res = evaluate_batch_feedback(
            candidates=fake_records,
            has_browser_executed=False,
        )
        assert res.escalation == FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION
        assert res.failure_category == FailureCategory.INCORRECT_CANDIDATE_CLASSIFICATION

    def test_case_c_companies_without_booth_with_modal_evidence(self):
        real_companies = [
            ExhibitorRecord(company_name="Alpha Tech Ltd", source_url="https://example.com"),
            ExhibitorRecord(company_name="Beta Robotics Inc", source_url="https://example.com"),
        ]
        res = evaluate_batch_feedback(
            candidates=real_companies,
            has_modal_evidence=True,
            has_browser_executed=False,
        )
        assert res.escalation == FeedbackEscalation.ESCALATE_TO_MODAL_ENRICHMENT

    def test_case_d_valid_exhibitors_proceed_to_reconciliation(self):
        verified_companies = [
            ExhibitorRecord(
                company_name="Gamma Industries Gmbh",
                booth="Hall 2, Stand 201",
                hall="Hall 2",
                source_url="https://example.com",
            ),
            ExhibitorRecord(
                company_name="Delta Chemical Solutions",
                booth="Booth D-4",
                source_url="https://example.com",
            ),
        ]
        res = evaluate_batch_feedback(
            candidates=verified_companies,
            has_browser_executed=False,
        )
        assert res.escalation == FeedbackEscalation.PROCEED_TO_RECONCILIATION
        assert res.verified_exhibitors >= 1

    def test_case_e_exhausted_strategies_terminate(self):
        res = evaluate_batch_feedback(
            candidates=[],
            has_dynamic_evidence=False,
            has_browser_executed=True,
        )
        assert res.escalation == FeedbackEscalation.TERMINATE_WITH_FAILURE
        assert res.failure_category == FailureCategory.CANDIDATE_EXTRACTION_FAILURE


class TestStrategyArbiterFeedbackIntegration:
    """Tests StrategyArbiter escalation when feedback reveals false clusters."""

    def test_arbiter_escalates_on_case_b_even_with_eight_records(self):
        arbiter = StrategyArbiter(ArbiterConfig(sparse_record_threshold=5))
        
        # 8 records that are all false clusters (events/sponsors)
        fake_records = [
            ExhibitorRecord(company_name=f"Expo {i} Summit", source_url="https://example.com")
            for i in range(1, 9)
        ]
        feedback = evaluate_batch_feedback(
            candidates=fake_records,
            has_browser_executed=False,
        )
        assert feedback.escalation == FeedbackEscalation.ESCALATE_TO_BROWSER_ENUMERATION

        decision, reason = arbiter.evaluate(
            current_phase="API",
            records=fake_records,
            expected_total=None,
            feedback_analysis=feedback,
        )
        # Without feedback, arbiter would say RECONCILIATION_READY because len=8 >= 5.
        # With feedback, it correctly escalates to BROWSER_ENUMERATION_REQUIRED!
        assert decision == ArbitrationDecision.BROWSER_ENUMERATION_REQUIRED
        assert "Feedback Engine Escalation" in reason
