"""
Tests for Phase 3 — Milestone 3: Legacy Extraction Refactoring.

Verifies:
1. Adapter interface compliance (BaseHTMLExtractorAdapter, LegacyBS4ExtractorAdapter).
2. Public router delegation and backend selection (default, explicit legacy, invalid).
3. Non-recursive execution flow.
4. Data contract, field-level parity, and return-type compatibility against _extract_html_records_internal.
5. Identity resolution and provenance compatibility.
6. Error-handling and edge-case behavior.
"""

import os
import pytest
from unittest.mock import patch, MagicMock

from app.models.exhibitor import ExhibitorRecord
from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
from app.extraction.html_records import (
    extract_html_records,
    _extract_html_records_internal,
)
from app.db.repository import compute_identity_hash


SAMPLE_CARD_HTML = """
<!DOCTYPE html>
<html>
<body>
    <div class="exhibitor-card">
        <h3 class="company-name">Acme Robotics Ltd</h3>
        <span class="hall">Hall 3</span>
        <span class="booth">Booth B-42</span>
        <p class="city">Munich, Germany</p>
        <a href="/exhibitors/acme-robotics" class="detail-link">View Profile</a>
        <a href="https://acme-robotics.example.com" class="website">Website</a>
    </div>
    <div class="exhibitor-card">
        <h3 class="company-name">Zenith Technologies Inc</h3>
        <span class="hall">Hall 1</span>
        <span class="booth">Booth A-10</span>
        <p class="city">Austin, USA</p>
        <a href="/exhibitors/zenith-tech" class="detail-link">View Profile</a>
        <a href="https://zenith-tech.example.com" class="website">Website</a>
    </div>
</body>
</html>
"""

SAMPLE_TABLE_HTML = """
<!DOCTYPE html>
<html>
<body>
    <table class="directory-table">
        <thead>
            <tr><th>Company</th><th>Stand</th><th>Country</th></tr>
        </thead>
        <tbody>
            <tr><td>Alpha Solar Corp</td><td>Hall 5 / 102</td><td>India</td></tr>
            <tr><td>Beta Aero Dynamics</td><td>Hall 2 / 205</td><td>France</td></tr>
        </tbody>
    </table>
</body>
</html>
"""

SAMPLE_LIST_HTML = """
<!DOCTYPE html>
<html>
<body>
    <ul class="exhibitor-list">
        <li><a href="https://company-one.com">Company One Technologies</a> - Stand 12</li>
        <li><a href="https://company-two.com">Company Two Global</a> - Stand 14</li>
    </ul>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 1. Adapter Interface Compliance
# ---------------------------------------------------------------------------

def test_adapter_interface_compliance():
    """Verify LegacyBS4ExtractorAdapter conforms to BaseHTMLExtractorAdapter contract."""
    assert issubclass(LegacyBS4ExtractorAdapter, BaseHTMLExtractorAdapter)
    adapter = LegacyBS4ExtractorAdapter()
    assert adapter.backend_name == "legacy"
    assert hasattr(adapter, "extract")
    assert callable(adapter.extract)


def test_base_adapter_cannot_be_instantiated_directly():
    """Verify BaseHTMLExtractorAdapter is an abstract class."""
    with pytest.raises(TypeError):
        BaseHTMLExtractorAdapter()  # type: ignore


# ---------------------------------------------------------------------------
# 2. Public Router Delegation & Backend Selection
# ---------------------------------------------------------------------------

def test_default_backend_selection_when_env_unset(monkeypatch):
    """When SCRAPER_HTML_BACKEND is not set, default deterministically to legacy."""
    monkeypatch.delenv("SCRAPER_HTML_BACKEND", raising=False)
    records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
    assert isinstance(records, list)
    assert len(records) == 2
    assert records[0].company_name == "Acme Robotics Ltd"
    assert records[1].company_name == "Zenith Technologies Inc"


def test_default_backend_selection_when_env_empty(monkeypatch):
    """When SCRAPER_HTML_BACKEND is empty string or whitespace, default to legacy."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "   ")
    records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
    assert len(records) == 2
    assert records[0].company_name == "Acme Robotics Ltd"


def test_explicit_legacy_backend_selection(monkeypatch):
    """When SCRAPER_HTML_BACKEND='legacy', execute legacy adapter."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "legacy")
    records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
    assert len(records) == 2
    assert records[0].company_name == "Acme Robotics Ltd"


def test_explicit_legacy_backend_case_insensitivity_and_aliases(monkeypatch):
    """Verify aliases and case insensitivity (LEGACY, bs4, beautifulsoup)."""
    for backend_val in ["LEGACY", "Legacy", "bs4", "BS4", "beautifulsoup"]:
        monkeypatch.setenv("SCRAPER_HTML_BACKEND", backend_val)
        records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
        assert len(records) == 2
        assert records[0].company_name == "Acme Robotics Ltd"


def test_invalid_backend_configuration_falls_back_deterministically(monkeypatch, caplog):
    """When an unrecognized backend is configured, log warning and fall back to legacy."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "nonexistent_backend_xyz")
    with caplog.at_level("WARNING"):
        records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
    assert len(records) == 2
    assert records[0].company_name == "Acme Robotics Ltd"
    assert any("Unknown or unsupported SCRAPER_HTML_BACKEND" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# 3. Non-Recursive Execution Flow
# ---------------------------------------------------------------------------

def test_non_recursive_routing_flow():
    """Verify that extract_html_records calls adapter.extract(), which calls _internal without recursing."""
    with patch.object(LegacyBS4ExtractorAdapter, "extract", wraps=LegacyBS4ExtractorAdapter().extract) as spy_adapter:
        with patch("app.extraction.html_records._extract_html_records_internal", wraps=_extract_html_records_internal) as spy_internal:
            records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
            assert len(records) == 2
            assert spy_adapter.call_count == 1
            assert spy_internal.call_count == 1


def test_internal_function_never_calls_public_router():
    """Verify _extract_html_records_internal operates independently and never calls extract_html_records."""
    with patch("app.extraction.html_records.extract_html_records") as mock_public_router:
        records = _extract_html_records_internal(SAMPLE_CARD_HTML, "https://example.com/expo")
        assert len(records) == 2
        mock_public_router.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Strict Field-Level Parity & Return-Type Compatibility
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("html_fixture,url", [
    (SAMPLE_CARD_HTML, "https://example.com/cards"),
    (SAMPLE_TABLE_HTML, "https://example.com/tables"),
    (SAMPLE_LIST_HTML, "https://example.com/lists"),
])
def test_strict_field_parity_with_internal_implementation(html_fixture, url):
    """
    Verify public extract_html_records produces byte-for-byte and field-for-field
    identical results to _extract_html_records_internal.
    """
    direct_records = _extract_html_records_internal(html_fixture, url)
    routed_records = extract_html_records(html_fixture, url)

    assert len(routed_records) == len(direct_records)
    for routed, direct in zip(routed_records, direct_records):
        assert isinstance(routed, ExhibitorRecord)
        assert routed.model_dump() == direct.model_dump()


# ---------------------------------------------------------------------------
# 5. Identity and Provenance Compatibility
# ---------------------------------------------------------------------------

def test_identity_hash_compatibility_on_extracted_records():
    """Verify records from refactored extraction integrate seamlessly with persistence identity hashing."""
    records = extract_html_records(SAMPLE_CARD_HTML, "https://example.com/expo")
    assert len(records) == 2

    hash1 = compute_identity_hash(records[0])
    hash2 = compute_identity_hash(records[1])

    assert isinstance(hash1, str)
    assert len(hash1) == 64  # SHA-256 hex digest
    assert isinstance(hash2, str)
    assert len(hash2) == 64
    assert hash1 != hash2


# ---------------------------------------------------------------------------
# 6. Error Handling & Edge Cases
# ---------------------------------------------------------------------------

def test_empty_html_handling():
    """Empty HTML returns an empty list without raising exceptions."""
    records = extract_html_records("", "https://example.com")
    assert records == []


def test_whitespace_only_html_handling():
    """Whitespace-only HTML returns an empty list."""
    records = extract_html_records("   \n\t  ", "https://example.com")
    assert records == []


def test_malformed_html_handling():
    """Malformed or severely truncated HTML is handled gracefully."""
    malformed = "<div><article><h3>Broken Tag Without Close <a href='foo'>"
    records = extract_html_records(malformed, "https://example.com")
    assert isinstance(records, list)


def test_non_exhibitor_page_returns_empty():
    """General informational page with no exhibitor structure returns empty list."""
    non_exhibitor_html = """
    <html><body>
        <h1>Welcome to our annual convention</h1>
        <p>Registration opens at 9 AM. Please bring your badge.</p>
    </body></html>
    """
    records = extract_html_records(non_exhibitor_html, "https://example.com")
    assert records == []
