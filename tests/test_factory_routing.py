"""
Tests for HTMLExtractorFactory and backend routing configuration.

Verifies:
1. Default configuration resolves to LegacyBS4ExtractorAdapter.
2. Explicit LEGACY, SCRAPLING, and HYBRID routing.
3. Invalid configuration produces safe default or strict error.
4. Shared worker pool re-use across adapters.
5. Public router compatibility.
"""

import pytest
from unittest.mock import patch

from app.config.backend import BackendConfig, ScraperHTMLBackend
from app.extraction.adapters.factory import HTMLExtractorFactory
from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
from app.extraction.adapters.scrapling_adapter import ScraplingExtractorAdapter
from app.extraction.adapters.hybrid_adapter import HybridExtractorAdapter
from app.extraction.html_records import extract_html_records


def test_factory_default_legacy(monkeypatch):
    """When SCRAPER_HTML_BACKEND is not set, factory returns LegacyBS4ExtractorAdapter."""
    monkeypatch.delenv("SCRAPER_HTML_BACKEND", raising=False)
    adapter = HTMLExtractorFactory.create()
    assert isinstance(adapter, LegacyBS4ExtractorAdapter)
    assert adapter.backend_name == "legacy"


def test_factory_explicit_legacy(monkeypatch):
    """When SCRAPER_HTML_BACKEND='legacy' or alias, returns LegacyBS4ExtractorAdapter."""
    for alias in ["legacy", "LEGACY", "bs4", "beautifulsoup"]:
        monkeypatch.setenv("SCRAPER_HTML_BACKEND", alias)
        adapter = HTMLExtractorFactory.create()
        assert isinstance(adapter, LegacyBS4ExtractorAdapter)


def test_factory_explicit_scrapling(monkeypatch):
    """When SCRAPER_HTML_BACKEND='scrapling', returns ScraplingExtractorAdapter."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "scrapling")
    adapter = HTMLExtractorFactory.create()
    assert isinstance(adapter, ScraplingExtractorAdapter)
    assert adapter.backend_name == "scrapling"


def test_factory_explicit_hybrid(monkeypatch):
    """When SCRAPER_HTML_BACKEND='hybrid', returns HybridExtractorAdapter."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "hybrid")
    adapter = HTMLExtractorFactory.create()
    assert isinstance(adapter, HybridExtractorAdapter)
    assert adapter.backend_name == "hybrid"


def test_factory_invalid_configuration_safe_default(monkeypatch, caplog):
    """When invalid backend is specified, logs warning and returns safe Legacy default."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "unsupported_backend_abc")
    with caplog.at_level("WARNING"):
        adapter = HTMLExtractorFactory.create()
    assert isinstance(adapter, LegacyBS4ExtractorAdapter)
    assert any("Unknown or unsupported SCRAPER_HTML_BACKEND" in r.message for r in caplog.records)


def test_backend_config_strict_mode(monkeypatch):
    """When strict=True, BackendConfig.from_env() raises ValueError on invalid input."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "invalid_option")
    with pytest.raises(ValueError) as exc:
        BackendConfig.from_env(strict=True)
    assert "Invalid SCRAPER_HTML_BACKEND" in str(exc.value) or "unsupported" in str(exc.value)


def test_factory_reuses_shared_worker_pool():
    """Verify Scrapling and Hybrid adapters share a single ParserWorkerPool instance."""
    HTMLExtractorFactory.reset_shared_worker_pool()

    config_scrapling = BackendConfig(backend=ScraperHTMLBackend.SCRAPLING)
    adapter_scrapling = HTMLExtractorFactory.create(config_scrapling)

    config_hybrid = BackendConfig(backend=ScraperHTMLBackend.HYBRID)
    adapter_hybrid = HTMLExtractorFactory.create(config_hybrid)

    assert isinstance(adapter_scrapling, ScraplingExtractorAdapter)
    assert isinstance(adapter_hybrid, HybridExtractorAdapter)

    # Scrapling adapter pool and hybrid's internal scrapling adapter pool must be the exact same instance
    assert adapter_scrapling.worker_pool is adapter_hybrid.scrapling_adapter.worker_pool


def test_extract_html_records_delegates_to_factory(monkeypatch):
    """Verify that public extract_html_records routes seamlessly via HTMLExtractorFactory."""
    monkeypatch.setenv("SCRAPER_HTML_BACKEND", "legacy")
    sample_html = """
    <div class="exhibitor-card">
        <h3>Apex Systems</h3>
        <span>Hall 1 / Stand 101</span>
    </div>
    <div class="exhibitor-card">
        <h3>Zenith Core</h3>
        <span>Hall 2 / Stand 202</span>
    </div>
    """
    records = extract_html_records(sample_html, "https://example.com/expo")
    assert len(records) == 2
    assert records[0].company_name == "Apex Systems"
    assert records[1].company_name == "Zenith Core"
