"""
Unit tests for ScraplingExtractorAdapter and in-memory parsing.

Verifies:
1. Basic in-memory HTML parsing using Scrapling Selector.
2. Card-based, table-based, and list-based HTML extraction.
3. Empty and malformed HTML handling.
4. Source URL propagation.
5. Contract compliance (ExhibitorRecord validation and normalization).
6. Strict network isolation (zero outbound HTTP/socket calls).
7. Invalid worker output rejection.
"""

import socket
import urllib.request
from unittest.mock import MagicMock, patch

import pytest
from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.models import ExtractionResult
from app.extraction.adapters.process_worker import ParserWorkerPool
from app.extraction.adapters.scrapling_adapter import (
    ScraplingExtractorAdapter,
    _parse_scrapling_internal,
)
from app.models.exhibitor import ExhibitorRecord


SAMPLE_CARD_HTML = """
<!DOCTYPE html>
<html>
<body>
    <div class="exhibitor-card">
        <h3 class="company-name">RoboTech Innovations</h3>
        <span class="hall">Hall 4</span>
        <span class="booth">Booth C-21</span>
        <span class="city">Berlin</span>
        <span class="country">Germany</span>
        <a href="mailto:info@robotech.example.com">Email Us</a>
        <a href="tel:+4930123456">Call Us</a>
        <a href="/exhibitors/robotech" class="profile">Profile</a>
        <a href="https://robotech.example.com" class="website">Official Site</a>
    </div>
    <div class="exhibitor-card">
        <h3 class="company-name">Quantum Sensors Corp</h3>
        <span class="hall">Hall 2</span>
        <span class="booth">Booth A-05</span>
        <span class="city">Tokyo</span>
        <span class="country">Japan</span>
        <a href="mailto:contact@quantumsensors.example.com">Email Us</a>
        <a href="/exhibitors/quantumsensors" class="profile">Profile</a>
        <a href="https://quantumsensors.example.com" class="website">Official Site</a>
    </div>
</body>
</html>
"""

SAMPLE_TABLE_HTML = """
<!DOCTYPE html>
<html>
<body>
    <table class="directory">
        <tr><th>Company</th><th>Location</th></tr>
        <tr><td>Apex Global Ltd</td><td>Hall 7 / Stall 401</td></tr>
        <tr><td>Beacon Dynamics</td><td>Hall 1 / Stand 12</td></tr>
    </table>
</body>
</html>
"""

SAMPLE_LIST_HTML = """
<!DOCTYPE html>
<html>
<body>
    <ul class="directory-list">
        <li><a href="https://acme-robotics.com">Acme Robotics Global</a></li>
        <li><a href="https://zephyr-systems.com">Zephyr Systems Ltd</a></li>
    </ul>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 1. Adapter Interface & Setup
# ---------------------------------------------------------------------------

def test_scrapling_adapter_interface():
    """Verify ScraplingExtractorAdapter adheres to BaseHTMLExtractorAdapter contract."""
    adapter = ScraplingExtractorAdapter()
    assert issubclass(ScraplingExtractorAdapter, BaseHTMLExtractorAdapter)
    assert adapter.backend_name == "scrapling"
    assert hasattr(adapter, "extract")
    assert callable(adapter.extract)


# ---------------------------------------------------------------------------
# 2. In-Memory Parsing Strategies
# ---------------------------------------------------------------------------

def test_parse_scrapling_cards():
    """Verify card-based parsing extracts all expected fields deterministically."""
    records = _parse_scrapling_internal(SAMPLE_CARD_HTML, "https://event.example.com/directory")
    assert len(records) == 2

    r0 = records[0]
    assert r0["company_name"] == "RoboTech Innovations"
    assert r0["hall"] == "4"
    assert r0["booth"] == "C-21"
    assert r0["city"] == "Berlin"
    assert r0["country"] == "Germany"
    assert r0["email"] == "info@robotech.example.com"
    assert r0["phone"] == "+4930123456"
    assert r0["website"] == "https://robotech.example.com"
    assert r0["detail_url"] == "https://event.example.com/exhibitors/robotech"
    assert r0["source_url"] == "https://event.example.com/directory"

    r1 = records[1]
    assert r1["company_name"] == "Quantum Sensors Corp"
    assert r1["hall"] == "2"
    assert r1["booth"] == "A-05"


def test_parse_scrapling_tables():
    """Verify table extraction fallback strategy."""
    records = _parse_scrapling_internal(SAMPLE_TABLE_HTML, "https://event.example.com/directory")
    assert len(records) == 2
    assert records[0]["company_name"] == "Apex Global Ltd"
    assert records[0]["hall"] == "7"
    assert records[1]["company_name"] == "Beacon Dynamics"
    assert records[1]["hall"] == "1"


def test_parse_scrapling_lists():
    """Verify list extraction fallback strategy."""
    records = _parse_scrapling_internal(SAMPLE_LIST_HTML, "https://event.example.com/directory")
    assert len(records) == 2
    assert records[0]["company_name"] == "Acme Robotics Global"
    assert records[0]["website"] == "https://acme-robotics.com"
    assert records[1]["company_name"] == "Zephyr Systems Ltd"


def test_parse_empty_and_whitespace_html():
    """Empty or whitespace HTML returns empty list immediately."""
    assert _parse_scrapling_internal("", "https://example.com") == []
    assert _parse_scrapling_internal("   \n\t  ", "https://example.com") == []


def test_parse_malformed_html():
    """Malformed HTML is handled gracefully without crashing."""
    malformed = "<article><h3>Unclosed Tag <a href='https://example.com'>Link"
    records = _parse_scrapling_internal(malformed, "https://example.com")
    assert isinstance(records, list)


# ---------------------------------------------------------------------------
# 3. Network Isolation Verification
# ---------------------------------------------------------------------------

def test_scrapling_parsing_makes_no_network_calls():
    """
    Empirically verify that Scrapling DOM parsing executes strictly in-memory
    without opening sockets or invoking HTTP transport libraries.
    """
    with patch("socket.socket.connect") as mock_socket_connect, \
         patch("urllib.request.urlopen") as mock_urlopen:

        records = _parse_scrapling_internal(SAMPLE_CARD_HTML, "https://example.com/expo")
        assert len(records) == 2

        mock_socket_connect.assert_not_called()
        mock_urlopen.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Adapter Execution & Contract Compatibility
# ---------------------------------------------------------------------------

def test_adapter_extract_returns_validated_exhibitor_records():
    """Verify ScraplingExtractorAdapter.extract() returns validated ExhibitorRecord objects."""
    adapter = ScraplingExtractorAdapter()
    records = adapter.extract(SAMPLE_CARD_HTML, "https://event.example.com/directory")

    assert len(records) == 2
    for r in records:
        assert isinstance(r, ExhibitorRecord)
        assert r.company_name
        assert r.source_url == "https://event.example.com/directory"


def test_adapter_handles_empty_html():
    """Adapter returns empty list for empty HTML without invoking worker pool."""
    mock_pool = MagicMock(spec=ParserWorkerPool)
    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool)

    records = adapter.extract("", "https://example.com")
    assert records == []
    mock_pool.execute_parse.assert_not_called()


def test_adapter_handles_worker_failure_gracefully_when_fallback_disabled():
    """Adapter returns empty list when worker returns non-success and fallback is disabled."""
    mock_pool = MagicMock(spec=ParserWorkerPool)
    mock_pool.execute_parse.return_value = ExtractionResult(
        status="ERROR",
        error_message="Simulated parsing crash",
    )
    adapter = ScraplingExtractorAdapter(worker_pool=mock_pool, enable_fallback=False)

    records = adapter.extract(SAMPLE_CARD_HTML, "https://example.com")
    assert records == []


def test_output_serialization_and_deserialization():
    """Verify WorkerMessage and record dicts are strictly picklable and serializable."""
    import json
    from app.extraction.adapters.models import WorkerMessage

    records = _parse_scrapling_internal(SAMPLE_CARD_HTML, "https://example.com/source")
    msg = WorkerMessage(
        status="SUCCESS",
        records=records,
        worker_pid=12345,
        metrics={"duration_ms": 12.5, "record_count": len(records)},
    )
    dumped = msg.model_dump()
    json_str = json.dumps(dumped)
    loaded = json.loads(json_str)
    validated = WorkerMessage.model_validate(loaded)

    assert validated.status == "SUCCESS"
    assert len(validated.records) == 2
    assert validated.records[0]["company_name"] == "RoboTech Innovations"
    assert validated.metrics["record_count"] == 2


def test_source_url_propagation_across_strategies():
    """Verify source_url is preserved across all extraction strategies."""
    custom_url = "https://my-custom-expo.org/exhibitors/list"
    card_recs = _parse_scrapling_internal(SAMPLE_CARD_HTML, custom_url)
    table_recs = _parse_scrapling_internal(SAMPLE_TABLE_HTML, custom_url)
    list_recs = _parse_scrapling_internal(SAMPLE_LIST_HTML, custom_url)

    assert all(r["source_url"] == custom_url for r in card_recs)
    assert all(r["source_url"] == custom_url for r in table_recs)
    assert all(r["source_url"] == custom_url for r in list_recs)

