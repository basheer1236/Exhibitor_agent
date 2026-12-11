"""
tests/test_indiaexpomart_pagination_remedy.py
Regression tests for paginated directory handling & scroll-to-end defaults in interactive.py.
"""

from unittest.mock import MagicMock

from app.browser.interactive import ClickPaginationController, InteractiveConfig, InteractiveDOMExplorer
from app.core.budget import DualTrackBudget


def test_default_config_supports_tall_scroll_and_multi_page_budget():
    cfg = InteractiveConfig()
    assert cfg.max_scroll_attempts >= 100
    assert cfg.overall_timeout_seconds >= 120.0


def test_paginated_directory_does_not_emit_scroll_max_attempts_reached():
    explorer = InteractiveDOMExplorer(budget=DualTrackBudget(max_pages=20), base_url="https://indiaexpomart.in/exhibitor-directory/")
    page = MagicMock()
    page.content.return_value = "<html><body><div>page</div></body></html>"

    explorer.hydration_monitor.wait_for_hydration = MagicMock()
    explorer.load_more_controller.find_load_more_button = MagicMock(return_value=None)
    explorer.click_pagination_controller.find_next_page_control = MagicMock(return_value=MagicMock())
    explorer.click_pagination_controller.execute_click_pagination = MagicMock(
        return_value=(["<html>1</html>", "<html>2</html>", "<html>3</html>"], 3, False)
    )

    res = explorer.explore_directory(page, enable_scroll=True, enable_load_more=True, enable_modals=False, extract_associations=False)
    assert res.pages_visited == 3
    assert res.scroll_limit_reached is False
    assert "SCROLL:MAX_SCROLL_ATTEMPTS_REACHED" not in (res.stopping_reason or "")
    assert res.stopping_reason == "NATURAL_COMPLETION"


def test_click_pagination_matches_jet_filters_anchor_next_selector():
    ctrl = ClickPaginationController(InteractiveConfig())
    page = MagicMock()

    def _locator(sel):
        loc = MagicMock()
        if sel == "[class*='pagination' i] a:has-text('Next')":
            loc.first.count.return_value = 1
            loc.first.is_visible.return_value = True
            loc.first.is_disabled.return_value = False
            loc.first.get_attribute.return_value = None
        else:
            loc.first.count.return_value = 0
            loc.first.is_visible.return_value = False
        return loc

    page.locator.side_effect = _locator
    found = ctrl.find_next_page_control(page, 1)
    assert found is not None
