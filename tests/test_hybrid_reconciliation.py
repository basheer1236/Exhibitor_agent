"""
Tests for HybridExtractorAdapter and multi-source reconciliation.

Verifies:
1. Matching records from both engines merge seamlessly.
2. Unique discoveries by Legacy or Scrapling are preserved without loss.
3. Partial field population is enriched across engines.
4. Field conflicts are handled deterministically via existing ReconciliationEngine rules.
5. Duplicates are not duplicated in final output.
6. Empty or non-exhibitor HTML produces clean empty outcomes.
7. Resilience when one or both engines fail.
8. Differential comparison metrics and telemetry are accurately populated.
"""

from unittest.mock import MagicMock
import pytest

from app.models.exhibitor import ExhibitorRecord
from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.hybrid_adapter import HybridExtractorAdapter
from app.extraction.reconciliation import ReconciliationEngine


SAMPLE_HTML = "<html><body><div class='exhibitor-card'>Test</div></body></html>"
SOURCE_URL = "https://event.example.com/directory"


class MockExtractorAdapter(BaseHTMLExtractorAdapter):
    """Mock adapter returning pre-configured records or raising exceptions."""

    def __init__(self, backend_name: str, records: list[ExhibitorRecord], should_fail: bool = False):
        self._name = backend_name
        self._records = records
        self._should_fail = should_fail

    @property
    def backend_name(self) -> str:
        return self._name

    def extract(self, html: str, source_url: str) -> list[ExhibitorRecord]:
        if self._should_fail:
            raise RuntimeError(f"Engine {self._name} simulated failure")
        return list(self._records)


def test_hybrid_both_engines_return_matching_records():
    """When both engines extract identical records, they merge into a single record."""
    rec_leg = ExhibitorRecord(
        company_name="Apex Robotics Ltd",
        hall="4",
        booth="A-10",
        source_url=SOURCE_URL,
    )
    rec_scr = ExhibitorRecord(
        company_name="Apex Robotics Ltd",
        hall="4",
        booth="A-10",
        source_url=SOURCE_URL,
    )

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert len(reconciled) == 1
    assert reconciled[0].company_name == "Apex Robotics Ltd"
    assert reconciled[0].hall == "4"
    assert reconciled[0].booth == "A-10"

    comp = adapter.last_comparison
    assert comp is not None
    assert comp.legacy_count == 1
    assert comp.scrapling_count == 1
    assert comp.reconciled_count == 1
    assert comp.matched_count == 1
    assert comp.legacy_only_count == 0
    assert comp.scrapling_only_count == 0
    assert comp.reconciliation_outcome == "MATCHED"


def test_hybrid_legacy_discovers_records_scrapling_misses():
    """Records discovered exclusively by Legacy are preserved in the reconciled output."""
    rec_leg1 = ExhibitorRecord(company_name="Common Corp", hall="1", booth="101", source_url=SOURCE_URL)
    rec_leg2 = ExhibitorRecord(company_name="Legacy Only Systems", hall="2", booth="202", source_url=SOURCE_URL)
    rec_scr1 = ExhibitorRecord(company_name="Common Corp", hall="1", booth="101", source_url=SOURCE_URL)

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg1, rec_leg2])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr1])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert len(reconciled) == 2
    names = {r.company_name for r in reconciled}
    assert "Common Corp" in names
    assert "Legacy Only Systems" in names

    comp = adapter.last_comparison
    assert comp is not None
    assert comp.legacy_count == 2
    assert comp.scrapling_count == 1
    assert comp.reconciled_count == 2
    assert comp.legacy_only_count == 1
    assert comp.scrapling_only_count == 0


def test_hybrid_scrapling_discovers_records_legacy_misses():
    """Records discovered exclusively by Scrapling are preserved in the reconciled output."""
    rec_leg1 = ExhibitorRecord(company_name="Common Corp", hall="1", booth="101", source_url=SOURCE_URL)
    rec_scr1 = ExhibitorRecord(company_name="Common Corp", hall="1", booth="101", source_url=SOURCE_URL)
    rec_scr2 = ExhibitorRecord(company_name="Scrapling Modern Tools", hall="5", booth="505", source_url=SOURCE_URL)

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg1])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr1, rec_scr2])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert len(reconciled) == 2
    names = {r.company_name for r in reconciled}
    assert "Common Corp" in names
    assert "Scrapling Modern Tools" in names

    comp = adapter.last_comparison
    assert comp is not None
    assert comp.legacy_count == 1
    assert comp.scrapling_count == 2
    assert comp.reconciled_count == 2
    assert comp.scrapling_only_count == 1
    assert comp.legacy_only_count == 0


def test_hybrid_partial_field_enrichment():
    """Verify complementary fields are merged (Legacy has hall/booth, Scrapling has website/email)."""
    rec_leg = ExhibitorRecord(
        company_name="Apex Robotics",
        hall="3",
        booth="B-42",
        source_url=SOURCE_URL,
    )
    rec_scr = ExhibitorRecord(
        company_name="Apex Robotics",
        website="https://apex-robotics.example.com",
        email="contact@apex-robotics.example.com",
        city="Munich",
        source_url=SOURCE_URL,
    )

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert len(reconciled) == 1
    r = reconciled[0]
    assert r.company_name == "Apex Robotics"
    assert r.hall == "3"
    assert r.booth == "B-42"
    assert r.website == "https://apex-robotics.example.com"
    assert r.email == "contact@apex-robotics.example.com"
    assert r.city == "Munich"


def test_hybrid_field_conflicts_handled_deterministically():
    """Conflicting scalar fields at equal tier trigger conflict resolution without crash."""
    rec_leg = ExhibitorRecord(
        company_name="Apex Robotics",
        city="Berlin",
        hall="1",
        booth="100",
        source_url=SOURCE_URL,
    )
    rec_scr = ExhibitorRecord(
        company_name="Apex Robotics",
        city="Munich",  # Conflicting city
        hall="1",
        booth="100",
        source_url=SOURCE_URL,
    )

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert len(reconciled) == 1
    comp = adapter.last_comparison
    assert comp is not None
    assert comp.conflicts_detected >= 1
    assert comp.reconciliation_outcome == "CONFLICTS_RESOLVED"


def test_hybrid_duplicate_discoveries_not_duplicated():
    """Verify deduplicate_with_stats ensures no duplicate records enter output."""
    rec_leg = ExhibitorRecord(company_name="Acme Corp", source_url=SOURCE_URL)
    rec_scr = ExhibitorRecord(company_name="Acme Corp", source_url=SOURCE_URL)

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)
    assert len(reconciled) == 1


def test_hybrid_empty_html_handling():
    """Empty HTML yields empty list and sets clean telemetry."""
    adapter = HybridExtractorAdapter()
    records = adapter.extract("", SOURCE_URL)
    assert records == []
    assert adapter.last_comparison.reconciliation_outcome == "EMPTY"
    assert adapter.last_telemetry["requested_backend"] == "hybrid"


def test_hybrid_resilience_one_engine_fails():
    """When one engine fails with exception, the working engine's records are returned."""
    rec_leg = ExhibitorRecord(company_name="Resilient Corp", hall="1", source_url=SOURCE_URL)

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg], should_fail=False)
    scr_adapter = MockExtractorAdapter("scrapling", [], should_fail=True)
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert len(reconciled) == 1
    assert reconciled[0].company_name == "Resilient Corp"
    assert len(adapter.last_comparison.errors) == 1
    assert "Scrapling extraction error" in adapter.last_comparison.errors[0]


def test_hybrid_both_engines_fail():
    """When both engines fail, empty list is returned gracefully with both errors recorded."""
    leg_adapter = MockExtractorAdapter("legacy", [], should_fail=True)
    scr_adapter = MockExtractorAdapter("scrapling", [], should_fail=True)
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)

    assert reconciled == []
    assert len(adapter.last_comparison.errors) == 2


def test_hybrid_provenance_preservation():
    """Verify that multi-engine merging preserves field provenance in reconciled adaptive records."""
    rec_leg = ExhibitorRecord(company_name="Apex Corp", booth="101", source_url=SOURCE_URL)
    rec_scr = ExhibitorRecord(company_name="Apex Corp", website="https://apex.com", source_url=SOURCE_URL)

    leg_adapter = MockExtractorAdapter("legacy", [rec_leg])
    scr_adapter = MockExtractorAdapter("scrapling", [rec_scr])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)
    assert len(reconciled) == 1
    assert reconciled[0].booth == "101"
    assert reconciled[0].website == "https://apex.com"
    # Legacy record retains mapped confidence from Tier 3
    assert reconciled[0].confidence == 0.85


def test_hybrid_meaningful_exhibitor_html_zero_records():
    """When meaningful exhibitor HTML yields 0 records across both engines, outcome is cleanly EMPTY."""
    leg_adapter = MockExtractorAdapter("legacy", [])
    scr_adapter = MockExtractorAdapter("scrapling", [])
    adapter = HybridExtractorAdapter(legacy_adapter=leg_adapter, scrapling_adapter=scr_adapter)

    reconciled = adapter.extract(SAMPLE_HTML, SOURCE_URL)
    assert reconciled == []
    assert adapter.last_comparison.reconciliation_outcome == "EMPTY"
    assert adapter.last_comparison.reconciled_count == 0

