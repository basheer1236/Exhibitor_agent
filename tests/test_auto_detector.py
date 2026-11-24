"""
Unit tests for Module 2: DOM Structural Auto-Detector.
Verifies table detection, card grid clustering, field inference, and preview generation.
"""

import pytest
from app.extraction.dom.auto_detector import detect_repeated_structures


CARD_GRID_HTML = """
<!DOCTYPE html>
<html>
<body>
  <div class="header"><h1>Event Directory</h1></div>
  <div class="exhibitor-grid">
    <div class="exhibitor-card">
      <h3 class="company-name">Acme Technologies</h3>
      <div class="booth-info">Stand 101 - Hall 3</div>
      <p class="description">Leading manufacturer of robotics and AI systems.</p>
      <a class="website-link" href="https://acme-tech.example.com">Official Website</a>
      <a class="profile-link" href="/exhibitors/acme-101">View Details</a>
    </div>
    <div class="exhibitor-card">
      <h3 class="company-name">Global Robotics Corp</h3>
      <div class="booth-info">Stand 102 - Hall 3</div>
      <p class="description">Industrial automation solutions worldwide.</p>
      <a class="website-link" href="https://global-robotics.example.com">Official Website</a>
      <a class="profile-link" href="/exhibitors/global-102">View Details</a>
    </div>
    <div class="exhibitor-card">
      <h3 class="company-name">Apex Innovations</h3>
      <div class="booth-info">Stand 105 - Hall 4</div>
      <p class="description">Sustainable energy storage hardware.</p>
      <a class="website-link" href="https://apex-innovations.example.com">Official Website</a>
      <a class="profile-link" href="/exhibitors/apex-105">View Details</a>
    </div>
  </div>
</body>
</html>
"""

TABLE_HTML = """
<!DOCTYPE html>
<html>
<body>
  <table class="directory-table">
    <thead>
      <tr>
        <th>Company</th>
        <th>Stand</th>
        <th>Country</th>
        <th>Profile</th>
      </tr>
    </thead>
    <tbody>
      <tr>
        <td>Quantum Dynamics</td>
        <td>B-402</td>
        <td>Germany</td>
        <td><a href="/company/quantum">Details</a></td>
      </tr>
      <tr>
        <td>BioSynth Labs</td>
        <td>C-109</td>
        <td>Switzerland</td>
        <td><a href="/company/biosynth">Details</a></td>
      </tr>
      <tr>
        <td>Solaris Energy</td>
        <td>A-201</td>
        <td>United States</td>
        <td><a href="/company/solaris">Details</a></td>
      </tr>
    </tbody>
  </table>
</body>
</html>
"""


def test_detect_card_grid_structure():
    """Verifies that card grid layouts are detected with high confidence."""
    structures = detect_repeated_structures(CARD_GRID_HTML, source_url="https://expo.example.com")
    assert len(structures) >= 1
    
    top = structures[0]
    assert top.item_count == 3
    assert "exhibitor-card" in top.container_selector or "exhibitor-grid" in top.container_selector
    
    field_names = [f.name for f in top.fields]
    assert "company_name" in field_names
    assert len(top.preview_items) == 3
    assert top.preview_items[0]["company_name"] == "Acme Technologies"


def test_detect_table_structure():
    """Verifies that HTML tables with headers are detected accurately."""
    structures = detect_repeated_structures(TABLE_HTML, source_url="https://expo.example.com")
    assert len(structures) >= 1
    
    table_struct = next((s for s in structures if s.structure_type == "table"), None)
    assert table_struct is not None
    assert table_struct.item_count == 3
    assert len(table_struct.preview_items) == 3
    assert table_struct.preview_items[0]["company"] == "Quantum Dynamics"
    assert table_struct.preview_items[1]["country"] == "Switzerland"


def test_empty_or_trivial_html():
    """Verifies that non-repeating trivial HTML yields no false structures."""
    trivial_html = "<html><body><p>Hello World</p><a href='/login'>Login</a></body></html>"
    structures = detect_repeated_structures(trivial_html)
    assert len(structures) == 0
