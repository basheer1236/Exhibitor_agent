"""
tests/test_scrapling_dependency_lock.py
Phase 3 Milestone 1: Dependency Verification & Lock Validation Test Suite
"""

import sys
from pathlib import Path
import pytest


def test_core_scrapling_imports():
    """Verify Scrapling and its transitive dependencies import cleanly."""
    import scrapling
    from scrapling import Selector
    import cssselect
    import orjson
    import tld
    import w3lib

    assert scrapling.__version__ == "0.5.1", f"Expected scrapling 0.5.1, got {scrapling.__version__}"


def test_scrapling_selector_in_memory_parsing():
    """Verify Scrapling Selector parses in-memory HTML without network dependencies."""
    from scrapling import Selector

    html = """
    <html>
        <body>
            <div class="exhibitor-card">
                <h3 class="name">Precision Technologies Ltd</h3>
                <span class="booth">Hall 1, Stand A-10</span>
            </div>
        </body>
    </html>
    """
    page = Selector(html)
    cards = page.css(".exhibitor-card")
    assert len(cards) == 1

    name_els = cards[0].css(".name")
    booth_els = cards[0].css(".booth")

    assert len(name_els) > 0
    assert len(booth_els) > 0

    name = name_els[0].text.strip()
    booth = booth_els[0].text.strip()

    assert name == "Precision Technologies Ltd"
    assert booth == "Hall 1, Stand A-10"


def test_baseline_packages_unaffected():
    """Verify existing baseline Agent 1 packages remain healthy and importable."""
    import pydantic
    import fastapi
    import psycopg
    import playwright
    import bs4
    import requests
    import lxml

    assert pydantic.__version__.startswith("2.")
    assert lxml.__version__ == "6.1.3"


def test_dependency_lockfile_integrity():
    """Verify requirements-scrapling.txt additions against baseline and complete lock."""
    root_dir = Path(__file__).parent.parent
    baseline_path = root_dir / "requirements-baseline.txt"
    scrapling_path = root_dir / "requirements-scrapling.txt"
    complete_path = root_dir / "requirements-complete-lock.txt"

    assert baseline_path.exists(), "requirements-baseline.txt must exist"
    assert scrapling_path.exists(), "requirements-scrapling.txt must exist"
    assert complete_path.exists(), "requirements-complete-lock.txt must exist"

    baseline_pkgs = {
        line.strip().split("==")[0].lower()
        for line in baseline_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    scrapling_pkgs = {
        line.strip().split("==")[0].lower()
        for line in scrapling_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    complete_pkgs = {
        line.strip().split("==")[0].lower()
        for line in complete_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }

    assert len(scrapling_pkgs) == 5, f"Expected 5 scrapling packages, found {len(scrapling_pkgs)}"
    assert scrapling_pkgs == {"scrapling", "cssselect", "orjson", "tld", "w3lib"}
    assert scrapling_pkgs.issubset(complete_pkgs), "All scrapling packages must be present in complete lock"
    assert baseline_pkgs.issubset(complete_pkgs), "All baseline packages must be preserved in complete lock"
    assert len(complete_pkgs) == len(baseline_pkgs) + len(scrapling_pkgs), "Complete lock must equal baseline + scrapling"
