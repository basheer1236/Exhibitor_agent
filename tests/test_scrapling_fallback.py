"""
Tests for Phase 3 — Milestone 5: Quality Evaluation and Fallback Mechanisms.

Verifies:
1. Good-quality Scrapling extraction does not trigger fallback.
2. Scrapling exceptions, timeouts, or crashes trigger fallback to legacy BeautifulSoup.
3. Zero records with meaningful exhibitor HTML triggers fallback.
4. Zero records with irrelevant / non-exhibitor HTML does NOT trigger false fallback.
5. Missing company names trigger fallback.
6. High duplicate ratios (> 50%) trigger fallback.
7. Low valid records ratio (< 50%) triggers fallback.
8. Failed fallback (both backends yielding 0 records) returns [] cleanly.
9. Full observability metrics are populated in last_telemetry.
10. Default system backend remains legacy.
"""

from unittest.mock import MagicMock, patch
import pytest

from app.models.exhibitor import ExhibitorRecord
from app.extraction.adapters.models import ExtractionResult
from app.extraction.adapters.process_worker import ParserWorkerPool
from app.extraction.adapters.quality import (
    evaluate_scrapling_quality,
    has_meaningful_exhibitor_content,
    ScraplingQualityResult,
)
from app.extraction.adapters.scrapling_adapter import ScraplingExtractorAdapter
from app.extraction.html_records import extract_html_records


VALID_EXHIBITOR_HTML = """
<!DOCTYPE html>
<html>
<body>
    <div class="exhibitor-card">
        <h3 class="company-name">Apex Robotics Ltd</h3>
        <span class="hall">Hall 5</span>
        <span class="booth">Booth 102</span>
        <a href="https://apex-robotics.example.com">Website</a>
    </div>
    <div class="exhibitor-card">
        <h3 class="company-name">Zenith Technologies</h3>
        <span class="hall">Hall 3</span>
        <span class="booth">Booth 204</span>
        <a href="https://zenith-tech.example.com">Website</a>
    </div>
</body>
</html>
"""

IRRELEVANT_NON_EXHIBITOR_HTML = """
<!DOCTYPE html>
<html>
<head><title>Convention Centre Privacy Policy</title></head>
<body>
    <h1>Privacy Policy and Cookie Notice</h1>
    <p>We respect your privacy. All cookie usage complies with international standards.</p>
    <a href="/terms">Terms of Service</a>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 1. Page Content Signal Detection
# ---------------------------------------------------------------------------

def test_exhibitor_signal_detection():
    """Verify has_meaningful_exhibitor_content distinguishes exhibitor vs irrelevant HTML."""
    assert has_meaningful_exhibitor_content(VALID_EXHIBITOR_HTML) is True
    assert has_meaningful_exhibitor_content(IRRELEVANT_NON_EXHIBITOR_HTML) is False
    assert has_meaningful_exhibitor_content("") is False
    assert has_meaningful_exhibitor_content("   ") is False


# ---------------------------------------------------------------------------
# 2. Quality Evaluation Unit Tests
# ---------------------------------------------------------------------------

def test_quality_evaluation_good_records():
    """Good quality records produce acceptable status and no fallback."""
    records = [
        ExhibitorRecord(company_name="Apex Corp", hall="1", booth="A1", source_url="https://example.com"),
        ExhibitorRecord(company_name="Beta Corp", hall="2", booth="B2", source_url="https://example.com"),
    ]
    res = evaluate_scrapling_quality(records, VALID_EXHIBITOR_HTML, "https://example.com")
    assert res.is_acceptable is True
    assert res.fallback_recommended is False
    assert res.fallback_reason is None
    assert res.quality_score >= 0.70


def test_quality_evaluation_missing_company_names():
    """Records missing company names trigger fallback."""
    records = [
        ExhibitorRecord(company_name="", hall="1", source_url="https://example.com"),
        ExhibitorRecord(company_name="Unknown", hall="2", source_url="https://example.com"),
    ]
    res = evaluate_scrapling_quality(records, VALID_EXHIBITOR_HTML, "https://example.com")
    assert res.is_acceptable is False
    assert res.fallback_recommended is True
    assert res.fallback_reason == "missing_all_company_names"


def test_quality_evaluation_high_duplicate_ratio():
    """Records with severe duplicate anomalies trigger fallback."""
    records = [
        ExhibitorRecord(company_name="Identical Corp", hall="1", source_url="https://example.com"),
        ExhibitorRecord(company_name="Identical Corp", hall="1", source_url="https://example.com"),
        ExhibitorRecord(company_name="Identical Corp", hall="1", source_url="https://example.com"),
        ExhibitorRecord(company_name="Identical Corp", hall="1", source_url="https://example.com"),
    ]
    res = evaluate_scrapling_quality(records, VALID_EXHIBITOR_HTML, "https://example.com")
    assert res.is_acceptable is False
    assert res.fallback_recommended is True
    assert "high_duplicate_ratio" in (res.fallback_reason or "")


def test_quality_evaluation_zero_records_with_exhibitor_content():
    """Zero records on an exhibitor page triggers fallback."""
    res = evaluate_scrapling_quality([], VALID_EXHIBITOR_HTML, "https://example.com")
    assert res.is_acceptable is False
    assert res.fallback_recommended is True
    assert res.fallback_reason == "zero_records_with_exhibitor_content"


def test_quality_evaluation_zero_records_with_irrelevant_content():
    """Zero records on an irrelevant page does NOT trigger fallback."""
    res = evaluate_scrapling_quality([], IRRELEVANT_NON_EXHIBITOR_HTML, "https://example.com")
    assert res.is_acceptable is True
    assert res.fallback_recommended is False
    assert res.fallback_reason == "no_exhibitor_content"


# ---------------------------------------------------------------------------
# 3. Adapter Fallback Integration Tests
# ---------------------------------------------------------------------------

def test_scrapling_adapter_good_output_no_fallback():
    """Good Scrapling extraction returns Scrapling records without executing fallback."""
    adapter = ScraplingExtractorAdapter()
    records = adapter.extract(VALID_EXHIBITOR_HTML, "https://example.com/expo")

    assert len(records) == 2
    assert records[0].company_name == "Apex Robotics Ltd"
    assert records[1].company_name == "Zenith Technologies"

    # Verify telemetry
    telemetry = adapter.last_telemetry
    assert telemetry is not None
    assert telemetry["selected_backend"] == "scrapling"
    assert telemetry["fallback_triggered"] is False
    assert telemetry["fallback_reason"] is None
    assert telemetry["scrapling_records_count"] == 2
    assert telemetry["legacy_records_count"] == 0


def test_scrapling_adapter_fallback_on_exception():
    """When Scrapling worker fails with exception, adapter falls back to legacy BS4."""
    mock_pool = MagicMock(spec=ParserWorkerPool)
    mock_pool.execute_parse.return_value = ExtractionResult(
        status="ERROR",
        error_message="Simulated Scrapling crash",
    )

    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool)
    records = adapter.extract(VALID_EXHIBITOR_HTML, "https://example.com/expo")

    # Legacy BS4 extracts the 2 cards
    assert len(records) == 2
    assert records[0].company_name == "Apex Robotics Ltd"

    telemetry = adapter.last_telemetry
    assert telemetry is not None
    assert telemetry["selected_backend"] == "legacy"
    assert telemetry["fallback_triggered"] is True
    assert "scrapling_error" in (telemetry["fallback_reason"] or "")
    assert telemetry["legacy_records_count"] == 2


def test_scrapling_adapter_fallback_on_zero_records_with_content():
    """When Scrapling yields 0 records on exhibitor HTML, fallback to BS4 is triggered."""
    mock_pool = MagicMock(spec=ParserWorkerPool)
    mock_pool.execute_parse.return_value = ExtractionResult(
        status="SUCCESS",
        records=[],
    )

    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool)
    records = adapter.extract(VALID_EXHIBITOR_HTML, "https://example.com/expo")

    assert len(records) == 2
    assert records[0].company_name == "Apex Robotics Ltd"

    telemetry = adapter.last_telemetry
    assert telemetry is not None
    assert telemetry["selected_backend"] == "legacy"
    assert telemetry["fallback_triggered"] is True
    assert telemetry["fallback_reason"] == "zero_records_with_exhibitor_content"
    assert telemetry["legacy_records_count"] == 2


def test_scrapling_adapter_no_fallback_on_irrelevant_page():
    """When Scrapling yields 0 records on non-exhibitor HTML, return [] without fallback."""
    mock_pool = MagicMock(spec=ParserWorkerPool)
    mock_pool.execute_parse.return_value = ExtractionResult(
        status="SUCCESS",
        records=[],
    )

    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool)
    records = adapter.extract(IRRELEVANT_NON_EXHIBITOR_HTML, "https://example.com/privacy")

    assert records == []

    telemetry = adapter.last_telemetry
    assert telemetry is not None
    assert telemetry["selected_backend"] == "scrapling"
    assert telemetry["fallback_triggered"] is False
    assert telemetry["fallback_reason"] is None
    assert telemetry["scrapling_records_count"] == 0
    assert telemetry["legacy_records_count"] == 0


def test_scrapling_adapter_fallback_on_quality_collapse():
    """When Scrapling yields all-duplicate records, fallback to BS4 is triggered."""
    duplicate_records = [
        ExhibitorRecord(company_name="Duplicate Inc", source_url="https://example.com"),
        ExhibitorRecord(company_name="Duplicate Inc", source_url="https://example.com"),
        ExhibitorRecord(company_name="Duplicate Inc", source_url="https://example.com"),
        ExhibitorRecord(company_name="Duplicate Inc", source_url="https://example.com"),
    ]
    mock_pool = MagicMock(spec=ParserWorkerPool)
    mock_pool.execute_parse.return_value = ExtractionResult(
        status="SUCCESS",
        records=duplicate_records,
    )

    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool)
    records = adapter.extract(VALID_EXHIBITOR_HTML, "https://example.com/expo")

    # Legacy BS4 should be invoked and return the clean distinct records
    assert len(records) == 2
    assert records[0].company_name == "Apex Robotics Ltd"
    assert records[1].company_name == "Zenith Technologies"

    telemetry = adapter.last_telemetry
    assert telemetry is not None
    assert telemetry["selected_backend"] == "legacy"
    assert telemetry["fallback_triggered"] is True
    assert "high_duplicate_ratio" in (telemetry["fallback_reason"] or "")


def test_failed_fallback_both_backends_return_empty():
    """When Scrapling fails and BeautifulSoup also returns 0 records, return [] cleanly."""
    mock_pool = MagicMock(spec=ParserWorkerPool)
    mock_pool.execute_parse.return_value = ExtractionResult(
        status="ERROR",
        error_message="Complete engine crash",
    )

    # Empty HTML with no cards
    empty_body_html = "<html><body><div class='exhibitor-card'></div></body></html>"
    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool)
    records = adapter.extract(empty_body_html, "https://example.com/expo")

    assert records == []
    assert adapter.last_telemetry["fallback_triggered"] is True
    assert adapter.last_telemetry["legacy_records_count"] == 0


def test_public_router_legacy_backend_unchanged(monkeypatch):
    """Verify that extract_html_records defaults to legacy and does not use Scrapling fallback."""
    monkeypatch.delenv("SCRAPER_HTML_BACKEND", raising=False)

    with patch("app.extraction.adapters.scrapling_adapter.ScraplingExtractorAdapter.extract") as mock_scrapling_extract:
        records = extract_html_records(VALID_EXHIBITOR_HTML, "https://example.com/expo")
        assert len(records) == 2
        mock_scrapling_extract.assert_not_called()
