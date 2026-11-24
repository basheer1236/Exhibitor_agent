"""
Unit tests for Module 5: AI Extraction Assistant.
Verifies natural language prompt parsing, field mapping, and recipe generation.
"""

import pytest
from app.services.ai_assistant import AIExtractionAssistant


SAMPLE_DIRECTORY_HTML = """
<div class="directory-list">
  <div class="card">
    <h3 class="company-title">Delta Microelectronics</h3>
    <div class="booth-tag">Booth 401</div>
    <div class="hall-tag">Hall 2</div>
    <a class="website" href="https://delta-micro.example.com">Website</a>
  </div>
  <div class="card">
    <h3 class="company-title">Epsilon Aerospace</h3>
    <div class="booth-tag">Booth 402</div>
    <div class="hall-tag">Hall 2</div>
    <a class="website" href="https://epsilon-aero.example.com">Website</a>
  </div>
  <div class="card">
    <h3 class="company-title">Zeta Robotics</h3>
    <div class="booth-tag">Booth 405</div>
    <div class="hall-tag">Hall 2</div>
    <a class="website" href="https://zeta-robotics.example.com">Website</a>
  </div>
</div>
"""


def test_parse_prompt_fields():
    """Verifies that natural language queries are parsed into canonical fields."""
    prompt = "Extract all exhibitor company names, booth numbers, websites and hall numbers"
    fields = AIExtractionAssistant.parse_requested_fields(prompt)
    
    assert "company_name" in fields
    assert "booth" in fields
    assert "website" in fields
    assert "hall" in fields


def test_ai_recipe_generation():
    """Verifies end-to-end recipe synthesis from a prompt and HTML DOM."""
    prompt = "Extract company name, booth and website link"
    rec = AIExtractionAssistant.build_recipe_from_prompt(
        prompt=prompt,
        html=SAMPLE_DIRECTORY_HTML,
        target_url="https://tradeshow.example.com",
    )

    assert rec.recipe is not None
    assert "card" in rec.recipe.container_selector
    field_names = [f.name for f in rec.recipe.fields]
    assert "company_name" in field_names
    assert len(rec.matched_fields) >= 2
    assert "Delta Microelectronics" in rec.explanation or "card" in rec.explanation
