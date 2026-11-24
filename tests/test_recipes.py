"""
Unit tests for Module 6 & Module 9: Scraping Recipes & Execution Engine.
"""

import pytest
from app.extraction.recipes.models import (
    AttributeType,
    FieldSelector,
    PaginationConfig,
    RecipeConfig,
)
from app.extraction.recipes.manager import RecipeManager
from app.extraction.recipes.executor import RecipeExecutor


SAMPLE_HTML = """
<div class="catalog">
  <div class="item">
    <h2 class="name">Alpha Corp</h2>
    <span class="booth">Booth 10A</span>
    <a class="website" href="https://alphacorp.example.com">Visit</a>
  </div>
  <div class="item">
    <h2 class="name">Beta LLC</h2>
    <span class="booth">Booth 12B</span>
    <a class="website" href="https://betallc.example.com">Visit</a>
  </div>
  <div class="item">
    <h2 class="name">Gamma Inc</h2>
    <span class="booth">Booth 14C</span>
    <a class="website" href="https://gammainc.example.com">Visit</a>
  </div>
</div>
"""


def test_recipe_lifecycle():
    """Verifies recipe creation, persistence, retrieval, and deletion."""
    recipe = RecipeConfig(
        recipe_id="test_rec_001",
        name="Test Directory Scraper",
        target_url="https://directory.example.com",
        container_selector="div.catalog > div.item",
        fields=[
            FieldSelector(name="company_name", selector="h2.name", attribute=AttributeType.TEXT, required=True),
            FieldSelector(name="booth", selector="span.booth", attribute=AttributeType.TEXT),
            FieldSelector(name="website", selector="a.website", attribute=AttributeType.HREF),
        ],
    )

    # Save
    saved = RecipeManager.save_recipe(recipe)
    assert saved.recipe_id == "test_rec_001"

    # Retrieve
    loaded = RecipeManager.get_recipe("test_rec_001")
    assert loaded is not None
    assert loaded.name == "Test Directory Scraper"
    assert len(loaded.fields) == 3

    # Delete
    deleted = RecipeManager.delete_recipe("test_rec_001")
    assert deleted is True
    assert RecipeManager.get_recipe("test_rec_001") is None


def test_recipe_execution():
    """Verifies deterministic record extraction using recipe rules against HTML."""
    recipe = RecipeConfig(
        recipe_id="test_rec_exec",
        name="Exec Test",
        target_url="https://directory.example.com",
        container_selector="div.item",
        fields=[
            FieldSelector(name="company_name", selector="h2.name", attribute=AttributeType.TEXT, required=True),
            FieldSelector(name="booth", selector="span.booth", attribute=AttributeType.TEXT),
            FieldSelector(name="website", selector="a.website", attribute=AttributeType.HREF),
        ],
    )

    executor = RecipeExecutor(use_browser=False)
    records = executor.extract_from_html(SAMPLE_HTML, recipe, "https://directory.example.com")

    assert len(records) == 3
    assert records[0]["company_name"] == "Alpha Corp"
    assert records[0]["booth"] == "Booth 10A"
    assert records[0]["website"] == "https://alphacorp.example.com"
    assert records[1]["company_name"] == "Beta LLC"
    assert records[2]["company_name"] == "Gamma Inc"
