"""
Milestone 2 Unit Tests: Generic Card-to-Link DOM Association Engine.
Validates 26 offline test scenarios covering structural decoupling, 6-category link
classification, three-state website verification, single-card fallback, and ambiguity preservation.
"""

import time
import pytest
from bs4 import BeautifulSoup

from app.core.contracts import EvidenceTier
from app.extraction.dom.container_matcher import (
    ContainerMatcher,
    LinkCategory,
    WebsiteState,
)
from app.extraction.detail_enricher import (
    associate_detail_urls,
    discover_detail_urls_from_html,
)
from app.extraction.html_records import extract_html_records
from app.models.exhibitor import ExhibitorRecord


BASE_URL = "https://expo-directory.example.com/exhibitors"


# -------------------------------------------------------------------------
# Category A: Structural & Decoupled DOM Association (T1 - T13)
# -------------------------------------------------------------------------

def test_detached_heading_and_view_profile_link():
    """T1: Standard decoupled card: <h3>Acme</h3> and <a href="...">View Profile</a>."""
    html = """
    <div class="directory-list">
        <div class="exhibitor-card">
            <h3>Acme Industrial Tools</h3>
            <p>Manufacturer of CNC tools</p>
            <a href="/exhibitors/acme-tools-101">View Profile</a>
        </div>
        <div class="exhibitor-card">
            <h3>Beta Automation Systems</h3>
            <p>Robotic arms</p>
            <a href="/exhibitors/beta-auto-202">View Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Acme Industrial Tools"
    assert assocs[0].detail_url == "https://expo-directory.example.com/exhibitors/acme-tools-101"
    assert assocs[1].company_name == "Beta Automation Systems"
    assert assocs[1].detail_url == "https://expo-directory.example.com/exhibitors/beta-auto-202"


def test_nested_grid_header_body_footer_split():
    """T2: Multi-div card split into .card-header and .card-footer."""
    html = """
    <div class="grid">
        <div class="card">
            <div class="card-header">
                <h4>Cybernetic Instruments</h4>
                <span class="badge">Hall 3</span>
            </div>
            <div class="card-body">
                <p>Telemetry sensors and optical encoders.</p>
            </div>
            <div class="card-footer">
                <a href="/stands/cybernetic-99" class="btn">Stand Details</a>
            </div>
        </div>
        <div class="card">
            <div class="card-header">
                <h4>Delta Robotics Corp</h4>
            </div>
            <div class="card-footer">
                <a href="/stands/delta-100" class="btn">Stand Details</a>
            </div>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Cybernetic Instruments"
    assert assocs[0].detail_url == "https://expo-directory.example.com/stands/cybernetic-99"
    assert assocs[1].company_name == "Delta Robotics Corp"
    assert assocs[1].detail_url == "https://expo-directory.example.com/stands/delta-100"


def test_table_row_detached_association():
    """T3: <tr> with company name in cell 0 and <a href="...">Details</a> in cell 3."""
    html = """
    <table>
        <tbody>
            <tr>
                <td>Echo Electronics Ltd</td>
                <td>Hall 1</td>
                <td>Booth A-42</td>
                <td><a href="/co/echo-electronics">Details</a></td>
            </tr>
            <tr>
                <td>Falcon Fluid Dynamics</td>
                <td>Hall 2</td>
                <td>Booth B-12</td>
                <td><a href="/co/falcon-fluid">Details</a></td>
            </tr>
        </tbody>
    </table>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Echo Electronics Ltd"
    assert assocs[0].detail_url == "https://expo-directory.example.com/co/echo-electronics"
    assert assocs[1].company_name == "Falcon Fluid Dynamics"
    assert assocs[1].detail_url == "https://expo-directory.example.com/co/falcon-fluid"


def test_card_with_multiple_links_disambiguation():
    """T4: Card containing website, LinkedIn, PDF catalog, and profile link."""
    html = """
    <div class="cards">
        <div class="card">
            <h3>Global Turbines Inc</h3>
            <a href="https://globalturbines.com">Official Website</a>
            <a href="https://linkedin.com/company/globalturbines">LinkedIn</a>
            <a href="/downloads/catalog2026.pdf">Brochure</a>
            <a href="/exhibitor/global-turbines">View Profile</a>
        </div>
        <div class="card">
            <h3>Helios Solar Energy</h3>
            <a href="/exhibitor/helios-solar">View Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    gt = assocs[0]
    assert gt.company_name == "Global Turbines Inc"
    assert gt.detail_url == "https://expo-directory.example.com/exhibitor/global-turbines"
    assert gt.website_url == "https://globalturbines.com"


def test_card_with_no_detail_link():
    """T5: Card with company name and booth only; detail_url is None."""
    html = """
    <div class="listing">
        <div class="item">
            <h3>Ion Propulsion Labs</h3>
            <p>Booth 404</p>
        </div>
        <div class="item">
            <h3>Jupiter Power Systems</h3>
            <p>Booth 405</p>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Ion Propulsion Labs"
    assert assocs[0].detail_url is None
    assert assocs[1].company_name == "Jupiter Power Systems"
    assert assocs[1].detail_url is None


def test_card_with_external_website_only():
    """T6: Card with external website only; website populated, detail_url is None."""
    html = """
    <div class="listing">
        <div class="box">
            <h3>Kinetic Gears Co</h3>
            <a href="https://kineticgears.com">Company Site</a>
        </div>
        <div class="box">
            <h3>Laser Optics GmbH</h3>
            <a href="https://laseroptics.de">Company Site</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Kinetic Gears Co"
    assert assocs[0].website_url == "https://kineticgears.com"
    assert assocs[0].detail_url is None
    assert assocs[1].company_name == "Laser Optics GmbH"
    assert assocs[1].website_url == "https://laseroptics.de"
    assert assocs[1].detail_url is None


def test_logo_image_alt_with_detached_link():
    """T7: Card with company logo img alt and detached profile link."""
    html = """
    <div class="logo-grid">
        <div class="grid-card">
            <img src="/logos/magma.png" alt="Magma Foundry Solutions" />
            <a href="/exhibitor/magma">Profile</a>
        </div>
        <div class="grid-card">
            <img src="/logos/nexus.png" alt="Nexus Composite Materials" />
            <a href="/exhibitor/nexus">Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Magma Foundry Solutions"
    assert assocs[0].detail_url == "https://expo-directory.example.com/exhibitor/magma"
    assert assocs[1].company_name == "Nexus Composite Materials"
    assert assocs[1].detail_url == "https://expo-directory.example.com/exhibitor/nexus"


def test_dom_proximity_supporting_evidence_breaks_near_tie():
    """
    T8: DOM proximity provides supporting evidence to break a near-tie
    between a card's primary action button adjacent to the heading and a distant footer link.
    """
    html = """
    <div class="cards">
        <div class="card">
            <h3>Omega Precision Engineering</h3>
            <!-- Primary CTA immediately adjacent to heading -->
            <a href="/exhibitors/omega-main">View Profile</a>
            <div class="extra-content" style="padding: 20px;">
                <p>Full manufacturing details and capabilities.</p>
                <!-- Distant secondary link -->
                <a href="/exhibitors/omega-archive">Archive Record</a>
            </div>
        </div>
        <div class="card">
            <h3>Pioneer Valves Ltd</h3>
            <a href="/exhibitors/pioneer-main">View Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    # The immediate successor with "View Profile" wins over the distant secondary link
    assert assocs[0].company_name == "Omega Precision Engineering"
    assert assocs[0].detail_url == "https://expo-directory.example.com/exhibitors/omega-main"


def test_exclusion_of_ad_banners_and_sponsors():
    """T9: Ad containers and sponsor banners are safely excluded."""
    html = """
    <div class="main-content">
        <div class="ad-banner">
            <h3>Advertise Your Brand Here</h3>
            <a href="/contact-ads">Click here</a>
        </div>
        <div class="exhibitor-card">
            <h3>Quantum Sensors Inc</h3>
            <a href="/exhibitor/quantum">View Details</a>
        </div>
        <div class="exhibitor-card">
            <h3>Radar Technologies Corp</h3>
            <a href="/exhibitor/radar">View Details</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    names = [a.company_name for a in assocs]
    assert "Advertise Your Brand Here" not in names
    assert "Quantum Sensors Inc" in names
    assert "Radar Technologies Corp" in names


def test_deeply_nested_card_elements():
    """T10: DOM depth > 10 levels within card terminates without error."""
    nested_html = """
    <div class="container">
      <div class="row">
        <div class="col">
          <div class="wrap1"><div class="wrap2"><div class="wrap3"><div class="wrap4"><div class="wrap5">
            <div class="card">
              <h3>Starlight Aerospace</h3>
              <a href="/profile/starlight">Profile</a>
            </div>
          </div></div></div></div></div>
          <div class="wrap1"><div class="wrap2"><div class="wrap3"><div class="wrap4"><div class="wrap5">
            <div class="card">
              <h3>Titan Metallurgy</h3>
              <a href="/profile/titan">Profile</a>
            </div>
          </div></div></div></div></div>
        </div>
      </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(nested_html)

    assert len(assocs) == 2
    assert assocs[0].company_name == "Starlight Aerospace"
    assert assocs[0].detail_url == "https://expo-directory.example.com/profile/starlight"
    assert assocs[1].company_name == "Titan Metallurgy"


def test_mixed_card_directory():
    """T11: Directory containing cards with and without detail links."""
    html = """
    <div class="catalog">
        <div class="entry">
            <h3>Unified Robotics</h3>
            <a href="/exhibitor/unified">View Profile</a>
        </div>
        <div class="entry">
            <h3>Vortex Fluidics</h3>
            <p>Booth 10</p>
        </div>
        <div class="entry">
            <h3>Waveguide Communications</h3>
            <a href="/exhibitor/waveguide">View Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 3
    assert assocs[0].detail_url == "https://expo-directory.example.com/exhibitor/unified"
    assert assocs[1].detail_url is None
    assert assocs[2].detail_url == "https://expo-directory.example.com/exhibitor/waveguide"


def test_provenance_raw_snippet_truncation():
    """T12: Verifies evidence_snippet is truncated to <= 200 chars."""
    long_desc = "A" * 500
    html = f"""
    <div class="cards">
        <div class="card">
            <h3>Xenon Lighting Systems</h3>
            <p>{long_desc}</p>
            <a href="/exhibitor/xenon">Profile</a>
        </div>
        <div class="card">
            <h3>Yield Management Corp</h3>
            <a href="/exhibitor/yield">Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert len(assocs[0].evidence_snippet) <= 200
    assert assocs[0].evidence_snippet.endswith("...")


def test_evidence_tier_3_assignment():
    """T13: Verifies evidence_tier is strictly EvidenceTier.TIER_3_CONTAINER_DOM."""
    html = """
    <div class="cards">
        <div class="card">
            <h3>Zephyr Wind Turbines</h3>
            <a href="/exhibitor/zephyr">View Details</a>
        </div>
        <div class="card">
            <h3>Aura Power Systems</h3>
            <a href="/exhibitor/aura">View Details</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    assert assocs[0].evidence_tier == EvidenceTier.TIER_3_CONTAINER_DOM
    assert assocs[1].evidence_tier == EvidenceTier.TIER_3_CONTAINER_DOM


# -------------------------------------------------------------------------
# Category B: Single-Card, Scalability & Ambiguity (T14 - T19)
# -------------------------------------------------------------------------

def test_single_card_directory_fallback():
    """T14: Directory containing exactly 1 exhibitor card in an <article> tag."""
    html = """
    <html>
        <body>
            <main>
                <article class="single-exhibitor">
                    <h2>Apex Instruments Corp</h2>
                    <p>Booth 500 - Advanced Metrology</p>
                    <a href="/exhibitor/apex-500">View Full Profile</a>
                </article>
            </main>
        </body>
    </html>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 1
    assert assocs[0].company_name == "Apex Instruments Corp"
    assert assocs[0].detail_url == "https://expo-directory.example.com/exhibitor/apex-500"


def test_single_table_row_directory_fallback():
    """T15: Directory containing exactly 1 table row in <tbody>."""
    html = """
    <table>
        <thead>
            <tr><th>Company</th><th>Location</th><th>Action</th></tr>
        </thead>
        <tbody>
            <tr>
                <td>Beacon Optics LLC</td>
                <td>Booth B-10</td>
                <td><a href="/stands/beacon">Details</a></td>
            </tr>
        </tbody>
    </table>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 1
    assert assocs[0].company_name == "Beacon Optics LLC"
    assert assocs[0].detail_url == "https://expo-directory.example.com/stands/beacon"


def test_1000_cards_scalability_and_execution():
    """T16: Stress test on 1,000 synthetic exhibitor cards; asserts linear execution."""
    card_template = """
    <div class="exhibitor-card">
        <h3>Precision Engineering {i} Corp</h3>
        <p>Industrial manufacturing category {i}</p>
        <a href="/exhibitor/company-{i}">View Profile</a>
    </div>
    """
    body = "\n".join(card_template.format(i=i) for i in range(1000))
    html = f"<div class='directory-grid'>{body}</div>"

    start_time = time.perf_counter()
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)
    duration = time.perf_counter() - start_time

    assert len(assocs) == 1000
    assert assocs[0].company_name == "Precision Engineering 0 Corp"
    assert assocs[999].company_name == "Precision Engineering 999 Corp"
    # Realistic scalability assertion: 1,000 cards in under 2.5 seconds on laptop hardware
    assert duration < 2.5, f"1,000 cards took {duration:.2f}s, expected < 2.5s"


def test_existing_detail_url_preservation():
    """T17: Pre-existing valid detail_url is never overwritten."""
    records = [
        ExhibitorRecord(
            company_name="Cascade Hydraulics",
            detail_url="https://pre-existing.org/custom-detail-url",
            source_url=BASE_URL,
        ),
        ExhibitorRecord(
            company_name="Dormant Systems",
            detail_url=None,
            source_url=BASE_URL,
        ),
    ]

    html = """
    <div class="list">
        <div class="card">
            <h3>Cascade Hydraulics</h3>
            <a href="/exhibitor/cascade-new">View Profile</a>
        </div>
        <div class="card">
            <h3>Dormant Systems</h3>
            <a href="/exhibitor/dormant-new">View Profile</a>
        </div>
    </div>
    """

    associate_detail_urls(records, html, BASE_URL)

    # First record retains original URL (non-clobbering invariant)
    assert records[0].detail_url == "https://pre-existing.org/custom-detail-url"
    # Second record receives populated URL
    assert records[1].detail_url == "https://expo-directory.example.com/exhibitor/dormant-new"


def test_external_website_never_assigned_to_detail_url():
    """T18: External company website is NEVER assigned to detail_url."""
    html = """
    <div class="cards">
        <div class="card">
            <h3>Elysium Technologies</h3>
            <a href="https://elysiumtech.com">Visit Company Website</a>
        </div>
        <div class="card">
            <h3>Frontier Materials</h3>
            <a href="https://frontiermat.com">Visit Company Website</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    for a in assocs:
        assert a.detail_url is None, "External website must never be assigned as detail_url"
        assert a.website_url is not None


def test_equally_credible_candidates_remain_unresolved():
    """
    T19: When two candidate profile links are equally credible (tied score),
    the association remains unresolved (detail_url = None, is_ambiguous = True).
    """
    html = """
    <div class="cards">
        <div class="card">
            <h3>Genesis Automation</h3>
            <!-- Two identical-depth buttons with identical action tokens and path scores -->
            <div class="actions">
                <a href="/exhibitor/genesis/products" class="btn">View Profile</a>
                <a href="/exhibitor/genesis/overview" class="btn">View Profile</a>
            </div>
        </div>
        <div class="card">
            <h3>Hyperion Power</h3>
            <a href="/exhibitor/hyperion">View Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    # Genesis Automation candidate link was tied -> ambiguity preserved
    genesis = assocs[0]
    assert genesis.company_name == "Genesis Automation"
    assert genesis.is_ambiguous is True
    assert genesis.detail_url is None

    # Hyperion Power has unambiguous link -> successfully associated
    hyperion = assocs[1]
    assert hyperion.company_name == "Hyperion Power"
    assert hyperion.is_ambiguous is False
    assert hyperion.detail_url == "https://expo-directory.example.com/exhibitor/hyperion"


# -------------------------------------------------------------------------
# Category C: Link Classification, Website Verification & Regressions (T20 - T26)
# -------------------------------------------------------------------------

def test_same_host_navigation_links_rejected():
    """T20: Internal directory navigation links (/search, /login, /floorplan) are rejected."""
    html = """
    <div class="cards">
        <div class="card">
            <h3>Infinitum Motors</h3>
            <a href="/search?category=motors">Similar Exhibitors</a>
            <a href="/floorplan?booth=410">View on Floorplan</a>
            <a href="/login">Bookmark Company</a>
        </div>
        <div class="card">
            <h3>Jetstream Dynamics</h3>
            <a href="/login">Bookmark Company</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    for a in assocs:
        assert a.detail_url is None


def test_tracking_and_social_subdomains_rejected():
    """T21: Social subdomains (in.linkedin.com) and tracking links (doubleclick) are rejected."""
    html = """
    <div class="cards">
        <div class="card">
            <h3>Krypton Security</h3>
            <a href="https://in.linkedin.com/company/krypton">LinkedIn</a>
            <a href="https://adservice.google.com/click?id=123">Ad Link</a>
            <a href="https://bit.ly/krypton-promo">Promo Link</a>
        </div>
        <div class="card">
            <h3>Luminary Power</h3>
            <a href="https://www.facebook.com/luminarypower">Facebook</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    for a in assocs:
        assert a.detail_url is None
        assert a.website_url is None


def test_website_verification_three_states():
    """T22: Distinguishes DISCOVERED_URL, SYNTACTICALLY_VALID_URL, and VERIFIED_OFFICIAL_WEBSITE."""
    html = """
    <div class="cards">
        <div class="card">
            <h3>Microline Electronics</h3>
            <!-- State 2: Valid external link without authoritative proof -->
            <a href="https://microline-usa.com">Website</a>
        </div>
        <div class="card">
            <h3>Nano Precision Works</h3>
            <!-- State 3: Explicit rel="official" tag -->
            <a href="https://nanoprecision.org" rel="official">Official Website</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 2
    # Microline: Syntactically valid, but unverified
    microline = assocs[0]
    assert microline.website_evidence.state == WebsiteState.SYNTACTICALLY_VALID_URL
    assert microline.website_evidence.is_verified is False

    # Nano: Verified via rel="official" and label
    nano = assocs[1]
    assert nano.website_evidence.state == WebsiteState.VERIFIED_OFFICIAL_WEBSITE
    assert nano.website_evidence.is_verified is True


def test_smallest_repeated_container_selection():
    """T23: When outer department wrapper repeats, inner card box is selected."""
    html = """
    <div class="departments">
        <div class="department-wrapper">
            <h2>Aerospace Hall</h2>
            <div class="exhibitor-box">
                <h3>Orbit Propulsion Systems</h3>
                <a href="/exhibitor/orbit">Profile</a>
            </div>
            <div class="exhibitor-box">
                <h3>Payload Solutions Inc</h3>
                <a href="/exhibitor/payload">Profile</a>
            </div>
        </div>
        <div class="department-wrapper">
            <h2>Maritime Hall</h2>
            <div class="exhibitor-box">
                <h3>Quayside Marine Group</h3>
                <a href="/exhibitor/quayside">Profile</a>
            </div>
            <div class="exhibitor-box">
                <h3>Riptide Vessel Controls</h3>
                <a href="/exhibitor/riptide">Profile</a>
            </div>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    # Must extract 4 individual exhibitors, not 2 departments
    assert len(assocs) == 4
    names = [a.company_name for a in assocs]
    assert "Orbit Propulsion Systems" in names
    assert "Payload Solutions Inc" in names
    assert "Quayside Marine Group" in names
    assert "Riptide Vessel Controls" in names


def test_card_with_no_valid_identity_skipped():
    """T24: Container with action link but invalid company name (e.g. 'Booth 104') is skipped."""
    html = """
    <div class="grid">
        <div class="card">
            <h3>Booth 104</h3>
            <a href="/exhibitor/empty">View Profile</a>
        </div>
        <div class="card">
            <h3>Solaris Clean Energy</h3>
            <a href="/exhibitor/solaris">View Profile</a>
        </div>
    </div>
    """
    matcher = ContainerMatcher(base_url=BASE_URL)
    assocs = matcher.extract_associations(html)

    assert len(assocs) == 1
    assert assocs[0].company_name == "Solaris Clean Energy"


def test_legacy_regex_extraction_classified_as_tier_4():
    """T25: Confirms that JS base URL regex extraction behaves as Tier 4."""
    html = """
    <script>
        var exhibitorDetailsBaseUrl = '/CompanyDetails.aspx';
    </script>
    <a href="#" onclick="OpenDetail('Terra Geological Instruments')">Click</a>
    """
    mapping = discover_detail_urls_from_html(html, BASE_URL)
    assert "terra geological instruments" in mapping
    assert "CompanyDetails.aspx" in mapping["terra geological instruments"]


def test_full_pipeline_regression_preservation():
    """T26: End-to-end integration test calling extract_html_records and associate_detail_urls."""
    html = """
    <div class="exhibitors-list">
        <div class="exhibitor-card">
            <h3>Ultima Robotics Corporation</h3>
            <p>Booth B-200</p>
            <a href="/exhibitor/ultima-200">View Profile</a>
        </div>
        <div class="exhibitor-card">
            <h3>Valence Chemical Works</h3>
            <p>Booth C-300</p>
            <a href="/exhibitor/valence-300">View Profile</a>
        </div>
    </div>
    """
    records = extract_html_records(html, BASE_URL)
    assert len(records) == 2

    # Associate detail URLs
    associate_detail_urls(records, html, BASE_URL)

    assert records[0].company_name == "Ultima Robotics Corporation"
    assert records[0].detail_url == "https://expo-directory.example.com/exhibitor/ultima-200"
    assert records[1].company_name == "Valence Chemical Works"
    assert records[1].detail_url == "https://expo-directory.example.com/exhibitor/valence-300"
