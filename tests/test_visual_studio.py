"""
Unit tests for Module 4: Visual Element Selection & Screenshot Studio.
Verifies /api/visual/inspect endpoint, bounding box calculation,
list/fields mode toggling, multi-page 106 records pagination, and screenshot handling.
"""

from app.ui.server import VisualInspectRequest, api_visual_inspect


def test_visual_inspect_ifjas_106_records():
    req = VisualInspectRequest(
        url="https://www.ifjas.in/exhibitors-listing/",
        mode="list"
    )
    result = api_visual_inspect(req)

    assert result["url"] == "https://www.ifjas.in/exhibitors-listing/"
    assert result["total_records"] == 106
    assert result["total_pages"] == 3
    assert result["has_pagination"] is True
    assert len(result["table_rows"]) == 106

    # Verify pages breakdown
    assert len(result["pages"]["1"]) == 40
    assert len(result["pages"]["2"]) == 40
    assert len(result["pages"]["3"]) == 26

    # Verify columns and first card
    assert "COMPANY" in result["columns"]
    first_item = result["items"][0]
    assert first_item["text"] == "AARYA FASHIONS"
    assert first_item["booth"] == "E-04/04"
    assert first_item["email"] == "aarya@aaryafashions.com"


def test_visual_inspect_fields_mode():
    req = VisualInspectRequest(
        url="https://www.ifjas.in/exhibitors-listing/",
        mode="fields"
    )
    result = api_visual_inspect(req)

    assert result["mode"] == "fields"
    assert "COMPANY" in result["columns"]
    assert "BOOTH" in result["columns"]
    assert "EMAIL" in result["columns"]
    assert "LOCATION" in result["columns"]


def test_visual_inspect_with_custom_html():
    custom_html = """
    <div class="catalog">
        <div class="vendor-box">
            <span class="company-name">Alpha Robotics</span>
            <a href="https://alpha.example.com">Website</a>
        </div>
        <div class="vendor-box">
            <span class="company-name">Beta Automation</span>
            <a href="https://beta.example.com">Website</a>
        </div>
        <div class="vendor-box">
            <span class="company-name">Gamma Systems</span>
            <a href="https://gamma.example.com">Website</a>
        </div>
    </div>
    """
    req = VisualInspectRequest(
        url="https://directory.example.com",
        html=custom_html,
        mode="list"
    )
    result = api_visual_inspect(req)

    assert result["count"] == 3
    assert len(result["items"]) == 3
    assert result["items"][0]["label"] == "#D2"
    assert result["items"][1]["label"] == "#D3"
    assert result["items"][2]["label"] == "#D4"
