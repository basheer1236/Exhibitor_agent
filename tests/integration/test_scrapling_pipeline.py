"""
Integration tests and comparative benchmark suite for Scrapling, Legacy BS4, and Hybrid backends.

Executes all three backends across 7 representative real-world fixture categories:
1. Card-based exhibitor directory
2. Table-based exhibitor directory
3. Generic list directory with limited structure
4. Incomplete contact details directory
5. Multi-section directory
6. Irrelevant non-exhibitor page
7. Malformed / partially missing HTML
"""

import time
from typing import Any, Dict, List, Set, Tuple
import pytest

from app.models.exhibitor import ExhibitorRecord
from app.extraction.html_records import extract_html_records
from app.quality.validator import validate_record


# ---------------------------------------------------------------------------
# Representative HTML Fixtures
# ---------------------------------------------------------------------------

FIXTURE_CARDS = """
<!DOCTYPE html>
<html>
<body>
    <div class="site-header"><header><a href="/">Home</a></header></div>
    <main class="directory-container">
        <h1>Exhibitor Directory 2026</h1>
        <div class="exhibitor-card">
            <h3 class="company-name">Apex Robotics Ltd</h3>
            <div class="meta-row">
                <span class="hall">Hall 4</span>
                <span class="booth">Booth B-101</span>
                <span class="city">Stuttgart</span>
                <span class="country">Germany</span>
            </div>
            <p class="description">Industrial robotic arm manufacturer and automation solutions.</p>
            <div class="contact-links">
                <a href="mailto:contact@apex-robotics.example.com">Email Apex</a>
                <a href="tel:+49711123456">Phone</a>
                <a href="https://apex-robotics.example.com" class="ext-web">Official Website</a>
                <a href="/exhibitors/apex-robotics" class="profile-link">View Detail Profile</a>
            </div>
        </div>
        <div class="exhibitor-card">
            <h3 class="company-name">Beacon Photonics Inc</h3>
            <div class="meta-row">
                <span class="hall">Hall 2</span>
                <span class="booth">Booth C-205</span>
                <span class="city">Boulder</span>
                <span class="country">USA</span>
            </div>
            <p class="description">Precision laser diodes and quantum sensor modules.</p>
            <div class="contact-links">
                <a href="mailto:info@beacon-photonics.example.com">Email Beacon</a>
                <a href="tel:+13035550199">Phone</a>
                <a href="https://beacon-photonics.example.com" class="ext-web">Official Website</a>
                <a href="/exhibitors/beacon-photonics" class="profile-link">View Detail Profile</a>
            </div>
        </div>
        <div class="exhibitor-card">
            <h3 class="company-name">Cybernetics Precision Systems</h3>
            <div class="meta-row">
                <span class="hall">Hall 1</span>
                <span class="booth">Booth A-12</span>
                <span class="city">Tokyo</span>
                <span class="country">Japan</span>
            </div>
            <p class="description">Servo drives and ultra-high-resolution motion controllers.</p>
            <div class="contact-links">
                <a href="mailto:sales@cybernetics-precision.example.com">Email Cybernetics</a>
                <a href="https://cybernetics-precision.example.com" class="ext-web">Official Website</a>
            </div>
        </div>
    </main>
    <footer class="site-footer"><p>Copyright 2026 Messe Hub</p></footer>
</body>
</html>
"""

FIXTURE_TABLE = """
<!DOCTYPE html>
<html>
<body>
    <div class="header"><h1>Event Directory</h1></div>
    <div class="table-responsive">
        <table class="exhibitor-directory-table">
            <thead>
                <tr>
                    <th>Company Name</th>
                    <th>Stand / Booth</th>
                    <th>City</th>
                    <th>Country</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td><a href="/profile/deltasolar">Delta Solar Technologies</a></td>
                    <td>Hall 3 - Stand 301</td>
                    <td>Ahmedabad</td>
                    <td>India</td>
                </tr>
                <tr>
                    <td><a href="/profile/ecomaterials">EcoMaterials GmbH</a></td>
                    <td>Hall 6 - Stand 614</td>
                    <td>Vienna</td>
                    <td>Austria</td>
                </tr>
                <tr>
                    <td><a href="/profile/fluxdynamics">Flux Dynamics Corp</a></td>
                    <td>Hall 1 - Stand 110</td>
                    <td>Detroit</td>
                    <td>USA</td>
                </tr>
            </tbody>
        </table>
    </div>
</body>
</html>
"""

FIXTURE_GENERIC_LIST = """
<!DOCTYPE html>
<html>
<body>
    <div class="exhibitor-list-wrapper">
        <h2>Participating Exhibitors</h2>
        <ul class="exhibitor-list">
            <li><a href="https://helios-energy.example.com">Helios Energy Systems</a> - Clean Energy</li>
            <li><a href="https://ironclad-tools.example.com">Ironclad Heavy Tools</a> - Construction Equipment</li>
            <li><a href="https://jupiter-networks.example.com">Jupiter Networks Ltd</a> - Industrial IoT</li>
            <li><a href="https://kinetic-drives.example.com">Kinetic Drives Global</a> - Motion Control</li>
            <li><a href="https://laser-optics.example.com">Laser Optics Tech</a> - Optical Sensors</li>
        </ul>
    </div>
</body>
</html>
"""

FIXTURE_INCOMPLETE_CONTACT = """
<!DOCTYPE html>
<html>
<body>
    <div class="directory-grid">
        <article class="exhibitor-item">
            <h4>Kestrel Avionics</h4>
            <div>Stand: 104</div>
        </article>
        <article class="exhibitor-item">
            <h4>Lumina Glassworks</h4>
            <div>Stand: 208</div>
        </article>
        <article class="exhibitor-item">
            <h4>Monarch Fasteners</h4>
            <div>Stand: 312</div>
        </article>
    </div>
</body>
</html>
"""

FIXTURE_MULTI_SECTION = """
<!DOCTYPE html>
<html>
<body>
    <section class="featured-section">
        <h2>Featured Premier Exhibitors</h2>
        <div class="exhibitor-card">
            <h3>Nexus Power Grid Corp</h3>
            <span class="hall">Hall 8</span>
            <span class="booth">Booth P-01</span>
            <a href="https://nexus-power.example.com">Website</a>
        </div>
    </section>
    <section class="standard-section">
        <h2>General Exhibitors</h2>
        <div class="exhibitor-card">
            <h3>Omni Sensor Systems</h3>
            <span class="hall">Hall 5</span>
            <span class="booth">Booth G-14</span>
            <a href="https://omni-sensors.example.com">Website</a>
        </div>
        <div class="exhibitor-card">
            <h3>Pioneer Filtration Ltd</h3>
            <span class="hall">Hall 5</span>
            <span class="booth">Booth G-22</span>
            <a href="https://pioneer-filtration.example.com">Website</a>
        </div>
    </section>
</body>
</html>
"""

FIXTURE_IRRELEVANT = """
<!DOCTYPE html>
<html>
<head><title>General Terms and Conditions</title></head>
<body>
    <h1>Terms of Attendance and Cookie Policy</h1>
    <p>By entering this venue, attendees agree to comply with health, safety, and security rules.</p>
    <p>Badges must be worn at all times. Registration fees are non-refundable.</p>
    <a href="/privacy">Privacy Notice</a>
</body>
</html>
"""

FIXTURE_MALFORMED = """
<!DOCTYPE html>
<html><body>
<div class="exhibitor-card">
    <h3>Quantum Drive Systems
    <span class="hall">Hall 10
    <span class="booth">Booth 99
    <a href="https://quantum-drive.example.com">Website
<div class="exhibitor-card">
    <h3>Radiant Thermal Core Ltd
    <span class="hall">Hall 10
    <span class="booth">Booth 100
    <a href="https://radiant-thermal.example.com">Website
"""


# ---------------------------------------------------------------------------
# Benchmark Metric Aggregator
# ---------------------------------------------------------------------------

def compute_metrics(records: List[ExhibitorRecord], duration_ms: float) -> Dict[str, Any]:
    """Compute standard completeness and validation metrics for a set of records."""
    total = len(records)
    if total == 0:
        return {
            "total_records": 0,
            "valid_records": 0,
            "unique_exhibitors": 0,
            "duplicate_records": 0,
            "missing_company_names": 0,
            "email_completeness": 0.0,
            "phone_completeness": 0.0,
            "website_completeness": 0.0,
            "location_completeness": 0.0,
            "duration_ms": round(duration_ms, 2),
        }

    valid_count = 0
    names = [r.company_name.strip().lower() for r in records if r.company_name]
    unique_names = set(names)
    duplicates = total - len(unique_names)
    missing_names = total - len(names)

    emails_count = sum(1 for r in records if r.email or r.emails)
    phones_count = sum(1 for r in records if r.phone or r.phones)
    websites_count = sum(1 for r in records if r.website)
    locations_count = sum(1 for r in records if r.booth or r.hall or r.city or r.address)

    for r in records:
        is_valid, _ = validate_record(r)
        if is_valid:
            valid_count += 1

    return {
        "total_records": total,
        "valid_records": valid_count,
        "unique_exhibitors": len(unique_names),
        "duplicate_records": duplicates,
        "missing_company_names": missing_names,
        "email_completeness": round(emails_count / total, 3),
        "phone_completeness": round(phones_count / total, 3),
        "website_completeness": round(websites_count / total, 3),
        "location_completeness": round(locations_count / total, 3),
        "duration_ms": round(duration_ms, 2),
    }


def execute_pipeline_benchmark(html: str, source_url: str) -> Dict[str, Any]:
    """Run extraction across all 3 backends and compute comparative metrics."""
    # 1. Legacy
    t0 = time.perf_counter()
    recs_legacy = extract_html_records(html, source_url)
    dur_legacy = (time.perf_counter() - t0) * 1000.0

    # 2. Scrapling
    from app.config.backend import BackendConfig, ScraperHTMLBackend
    from app.extraction.adapters.factory import HTMLExtractorFactory

    adapter_scrapling = HTMLExtractorFactory.create(BackendConfig(backend=ScraperHTMLBackend.SCRAPLING))
    t1 = time.perf_counter()
    recs_scrapling = adapter_scrapling.extract(html, source_url)
    dur_scrapling = (time.perf_counter() - t1) * 1000.0

    # 3. Hybrid
    adapter_hybrid = HTMLExtractorFactory.create(BackendConfig(backend=ScraperHTMLBackend.HYBRID))
    t2 = time.perf_counter()
    recs_hybrid = adapter_hybrid.extract(html, source_url)
    dur_hybrid = (time.perf_counter() - t2) * 1000.0

    # Differential discoveries
    leg_names = {r.company_name.strip().lower() for r in recs_legacy if r.company_name}
    scr_names = {r.company_name.strip().lower() for r in recs_scrapling if r.company_name}
    hyb_names = {r.company_name.strip().lower() for r in recs_hybrid if r.company_name}

    return {
        "legacy": compute_metrics(recs_legacy, dur_legacy),
        "scrapling": compute_metrics(recs_scrapling, dur_scrapling),
        "hybrid": compute_metrics(recs_hybrid, dur_hybrid),
        "differential": {
            "legacy_only": len(leg_names - scr_names),
            "scrapling_only": len(scr_names - leg_names),
            "both_discovered": len(leg_names & scr_names),
            "reconciled_total": len(hyb_names),
        },
    }


# ---------------------------------------------------------------------------
# Integration Tests for All 7 Scenarios
# ---------------------------------------------------------------------------

def test_integration_card_directory():
    """Verify card directory extraction across all backends."""
    results = execute_pipeline_benchmark(FIXTURE_CARDS, "https://event.example.com/cards")
    assert results["legacy"]["total_records"] == 3
    assert results["scrapling"]["total_records"] == 3
    assert results["hybrid"]["total_records"] == 3
    assert results["hybrid"]["valid_records"] == 3
    assert results["differential"]["both_discovered"] == 3


def test_integration_table_directory():
    """Verify table directory extraction across all backends."""
    results = execute_pipeline_benchmark(FIXTURE_TABLE, "https://event.example.com/tables")
    assert results["legacy"]["total_records"] == 3
    assert results["scrapling"]["total_records"] == 3
    assert results["hybrid"]["total_records"] == 3
    assert results["differential"]["both_discovered"] == 3


def test_integration_generic_list_directory():
    """Verify generic list extraction across all backends."""
    results = execute_pipeline_benchmark(FIXTURE_GENERIC_LIST, "https://event.example.com/lists")
    assert results["legacy"]["total_records"] == 5
    assert results["scrapling"]["total_records"] == 5
    assert results["hybrid"]["total_records"] == 5


def test_integration_incomplete_contact_directory():
    """Verify incomplete contact directory extracts available location/names."""
    results = execute_pipeline_benchmark(FIXTURE_INCOMPLETE_CONTACT, "https://event.example.com/incomplete")
    assert results["legacy"]["total_records"] == 3
    assert results["scrapling"]["total_records"] == 3
    assert results["hybrid"]["total_records"] == 3
    # Location completeness should be 1.0
    assert results["hybrid"]["location_completeness"] == 1.0


def test_integration_multi_section_directory():
    """Verify multi-section page captures exhibitors across sections."""
    results = execute_pipeline_benchmark(FIXTURE_MULTI_SECTION, "https://event.example.com/sections")
    assert results["legacy"]["total_records"] >= 2
    assert results["scrapling"]["total_records"] >= 2
    assert results["hybrid"]["total_records"] >= 2


def test_integration_irrelevant_page():
    """Verify irrelevant non-exhibitor page returns 0 records cleanly across all backends."""
    results = execute_pipeline_benchmark(FIXTURE_IRRELEVANT, "https://event.example.com/privacy")
    assert results["legacy"]["total_records"] == 0
    assert results["scrapling"]["total_records"] == 0
    assert results["hybrid"]["total_records"] == 0


def test_integration_malformed_html():
    """Verify malformed HTML is handled gracefully without crashes."""
    results = execute_pipeline_benchmark(FIXTURE_MALFORMED, "https://event.example.com/broken")
    # Must not crash; both or at least one engine should recover the records
    assert results["hybrid"]["total_records"] >= 1
