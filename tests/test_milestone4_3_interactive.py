"""
Offline Unit and Local Integration Tests for Milestone 4.3:
Generic Interactive Browser Exploration (Virtual Scroll, Load More, Modal Detail,
SPA Hydration Monitoring, and Plateau Detection).
"""

import time
from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import sync_playwright

from app.browser.interactive import (
    InteractiveConfig,
    InteractiveExplorationResult,
    SPAHydrationMonitor,
    VirtualScrollController,
    LoadMoreController,
    ModalDetailController,
    InteractiveDOMExplorer,
)
from app.core.budget import DualTrackBudget, DataRequestBudget
from app.extraction.dom.container_matcher import ContainerMatcher


# ===========================================================================
# 1. Scrollable Container Discovery & Nested Scrolling Tests
# ===========================================================================

def test_1_scrollable_directory_container_discovery():
    """Verifies that document-level scrolling returns None as container selector."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body style="height: 3000px;">
                <h1>Exhibitor List</h1>
                <div class="card">Company A</div>
            </body>
        </html>
        """)
        controller = VirtualScrollController(InteractiveConfig())
        container = controller.find_scrollable_container(page)
        assert container is None  # Document-level scrolling
        browser.close()


def test_2_nested_scroll_container_support():
    """Verifies detection of a nested element with overflow-y: auto/scroll and scrollable height."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div id="nested-directory" style="height: 300px; overflow-y: auto;">
                    <div style="height: 1500px;">
                        <div class="card">Company Nested 1</div>
                        <div class="card">Company Nested 2</div>
                    </div>
                </div>
            </body>
        </html>
        """)
        controller = VirtualScrollController(InteractiveConfig())
        container = controller.find_scrollable_container(page)
        assert container == "#nested-directory"
        browser.close()


def test_3_virtual_scroll_dom_growth():
    """Simulates infinite scrolling where scrolling down triggers new items to render."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body style="min-height: 2000px;">
                <div id="container">
                    <div class="card">Exhibitor 1</div>
                    <div class="card">Exhibitor 2</div>
                </div>
                <script>
                    window.addEventListener('scroll', () => {
                        const c = document.getElementById('container');
                        if (c.children.length < 6) {
                            const d = document.createElement('div');
                            d.className = 'card';
                            d.innerText = 'Exhibitor ' + (c.children.length + 1);
                            c.appendChild(d);
                        }
                    });
                </script>
            </body>
        </html>
        """)
        controller = VirtualScrollController(InteractiveConfig(max_scroll_attempts=5))
        iters, plateau = controller.execute_virtual_scroll(page, card_selector=".card")

        cards_count = page.locator(".card").count()
        assert cards_count > 2  # Grew dynamically
        assert iters >= 1
        browser.close()


def test_4_scroll_plateau_detection():
    """Verifies that scrolling stops when no new cards appear and bottom is reached."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body style="height: 1000px;">
                <div class="card">Company Fixed 1</div>
                <div class="card">Company Fixed 2</div>
            </body>
        </html>
        """)
        # Plateau threshold = 2
        controller = VirtualScrollController(InteractiveConfig(max_scroll_attempts=10, dom_plateau_threshold=2))
        iters, is_plateau = controller.execute_virtual_scroll(page, card_selector=".card")

        assert is_plateau is True
        assert iters <= 5  # Stopped early via plateau detection
        browser.close()


def test_5_maximum_scroll_attempts():
    """Verifies controller halts when max_scroll_attempts is reached."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body style="min-height: 10000px;">
                <div id="box"></div>
                <script>
                    window.addEventListener('scroll', () => {
                        const d = document.createElement('div');
                        d.className = 'card';
                        d.innerText = 'Infinite ' + Math.random();
                        document.getElementById('box').appendChild(d);
                    });
                </script>
            </body>
        </html>
        """)
        controller = VirtualScrollController(InteractiveConfig(max_scroll_attempts=4))
        iters, _ = controller.execute_virtual_scroll(page, card_selector=".card")

        assert iters == 4
        browser.close()


def test_6_budget_exhaustion_during_scrolling():
    """Virtual scroll stops immediately when budget reports exhausted."""
    budget = DualTrackBudget(data_track=DataRequestBudget(max_data_requests=1))
    # Exhaust budget
    budget.record_data_request()
    assert budget.is_exhausted()[0] is True

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<html><body style='height:3000px;'></body></html>")

        controller = VirtualScrollController(InteractiveConfig(max_scroll_attempts=10), budget=budget)
        iters, _ = controller.execute_virtual_scroll(page)

        # Halts immediately on first loop
        assert iters == 0
        browser.close()


# ===========================================================================
# 2. Load More Discovery & Interaction Tests
# ===========================================================================

def test_7_load_more_button_detection():
    """Discovers standard button with 'Load More' text."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div class="list"></div>
                <button id="btn-lm">Load More Exhibitors</button>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig())
        btn = controller.find_load_more_button(page)
        assert btn is not None
        assert "Load More" in btn.inner_text()
        browser.close()


def test_8_accessible_button_detection():
    """Discovers accessible [role='button'] with 'Show More' text."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div role="button" tabindex="0" class="custom-btn">Show More</div>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig())
        btn = controller.find_load_more_button(page)
        assert btn is not None
        assert "Show More" in btn.inner_text()
        browser.close()


def test_9_show_more_control_detection():
    """Discovers anchor styled as button with 'View More' text."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <a href="#more" class="btn btn-primary">View More Companies</a>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig())
        btn = controller.find_load_more_button(page)
        assert btn is not None
        assert "View More" in btn.inner_text()
        browser.close()


def test_10_successful_load_more_interaction():
    """Clicking Load More appends new exhibitor items to the DOM."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div id="dir">
                    <div class="card">Company 1</div>
                    <div class="card">Company 2</div>
                </div>
                <button id="more-btn" onclick="
                    const d = document.getElementById('dir');
                    const c3 = document.createElement('div');
                    c3.className = 'card';
                    c3.innerText = 'Company 3';
                    d.appendChild(c3);
                    this.remove();
                ">Load More</button>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig())
        clicks, _ = controller.execute_load_more(page, card_selector=".card")

        assert clicks == 1
        assert page.locator(".card").count() == 3
        browser.close()


def test_11_disabled_load_more_control():
    """A disabled button is not considered a valid Load More candidate."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <button disabled>Load More</button>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig())
        btn = controller.find_load_more_button(page)
        assert btn is None
        browser.close()


def test_12_no_growth_interaction_termination():
    """Terminates when clicking Load More button produces no new DOM cards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div class="card">Static Company</div>
                <button id="dummy" onclick="console.log('clicked but no new elements')">Load More</button>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig(max_interaction_attempts=10, dom_plateau_threshold=2))
        clicks, plateau = controller.execute_load_more(page, card_selector=".card")

        assert plateau is True
        assert clicks <= 3
        browser.close()


def test_13_destructive_form_submission_prevention():
    """Buttons with type='submit' inside forms are strictly excluded."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <form action="/login" method="POST">
                    <input type="text" name="user" />
                    <button type="submit">Load More</button>
                </form>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig())
        btn = controller.find_load_more_button(page)
        assert btn is None  # Excluded to avoid submitting forms
        browser.close()


# ===========================================================================
# 3. Modal Detail Controller Tests
# ===========================================================================

def test_14_modal_trigger_detection():
    """Discovers modal trigger elements via data attributes."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div class="card">
                    <h3>Alpha Tech</h3>
                    <button data-bs-toggle="modal" data-bs-target="#m1">Quick View</button>
                </div>
            </body>
        </html>
        """)
        controller = ModalDetailController(InteractiveConfig())
        triggers = controller._find_modal_triggers(page)
        assert len(triggers) == 1
        browser.close()


def test_15_modal_content_extraction():
    """Opens modal, extracts rendered content, and parses company details."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div class="card">
                    <button id="btn1" data-bs-toggle="modal" onclick="document.getElementById('modal1').style.display='block'">View Details</button>
                </div>
                <div id="modal1" role="dialog" style="display:none;" aria-modal="true">
                    <div class="modal-content">
                        <h2>Global Robotics Ltd</h2>
                        <p>Stand: Hall 4 - Booth B22</p>
                        <a href="https://globalrobotics.example.com" rel="official">Official Website</a>
                        <button class="close" onclick="document.getElementById('modal1').style.display='none'">Close</button>
                    </div>
                </div>
            </body>
        </html>
        """)
        controller = ModalDetailController(InteractiveConfig())
        results = controller.explore_modals(page, max_samples=1)

        assert len(results) == 1
        modal_info = list(results.values())[0]
        assert "Global Robotics" in modal_info["company_name"]
        assert "Hall 4 - Booth B22" in modal_info["text"]
        browser.close()


def test_16_modal_closing_after_success():
    """Verifies that modal dialog is closed after extraction via close button."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <button id="open" data-bs-toggle="modal" onclick="document.getElementById('m').style.display='block'">View</button>
                <div id="m" role="dialog" style="display:none;" aria-modal="true">
                    <h2>Company Details</h2>
                    <button class="close" onclick="document.getElementById('m').style.display='none'">X</button>
                </div>
            </body>
        </html>
        """)
        controller = ModalDetailController(InteractiveConfig())
        controller.explore_modals(page, max_samples=1)

        # Modal should be hidden after exploration
        assert not page.locator("#m").is_visible()
        browser.close()


def test_17_modal_closing_after_failure():
    """Verifies Escape key closes modal even if close button is missing."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <button id="open" data-bs-toggle="modal" onclick="document.getElementById('m').style.display='block'">View</button>
                <div id="m" role="dialog" style="display:none;" aria-modal="true">
                    <h2>No Close Button Modal</h2>
                </div>
                <script>
                    window.addEventListener('keydown', (e) => {
                        if (e.key === 'Escape') document.getElementById('m').style.display='none';
                    });
                </script>
            </body>
        </html>
        """)
        controller = ModalDetailController(InteractiveConfig())
        controller.explore_modals(page, max_samples=1)

        assert not page.locator("#m").is_visible()
        browser.close()


def test_18_maximum_modal_sample_enforcement():
    """Enforces max_modal_samples limit (e.g. 2 samples out of 5 available)."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <button data-bs-toggle="modal" id="b1" onclick="document.getElementById('m').style.display='block'">Card 1</button>
                <button data-bs-toggle="modal" id="b2" onclick="document.getElementById('m').style.display='block'">Card 2</button>
                <button data-bs-toggle="modal" id="b3" onclick="document.getElementById('m').style.display='block'">Card 3</button>
                <div id="m" role="dialog" style="display:none;">
                    <h2>Detail Sample</h2>
                    <button class="close" onclick="document.getElementById('m').style.display='none'">Close</button>
                </div>
            </body>
        </html>
        """)
        controller = ModalDetailController(InteractiveConfig(max_modal_samples=2))
        results = controller.explore_modals(page, max_samples=2)

        assert len(results) == 2
        browser.close()


def test_19_duplicate_exhibitor_card_prevention():
    """Same modal trigger encountered multiple times is explored only once."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <button data-bs-toggle="modal" id="same-btn" onclick="document.getElementById('m').style.display='block'">Duplicate Button</button>
                <div id="m" role="dialog" style="display:none;">
                    <h2>Same Company</h2>
                    <button class="close" onclick="document.getElementById('m').style.display='none'">Close</button>
                </div>
            </body>
        </html>
        """)
        controller = ModalDetailController(InteractiveConfig())
        # First trigger
        t1 = page.locator("#same-btn")
        # Trigger same again
        triggers = [t1, t1]
        with patch.object(controller, "_find_modal_triggers", return_value=triggers):
            results = controller.explore_modals(page)
            assert len(results) == 1
        browser.close()


# ===========================================================================
# 4. SPA Hydration Monitoring Tests
# ===========================================================================

def test_20_spa_hydration_readiness_detection():
    """Detects when JavaScript mounts cards dynamically."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div id="root">Loading application shell...</div>
                <script>
                    setTimeout(() => {
                        const root = document.getElementById('root');
                        root.innerHTML = '<div class="exhibitor-card">Hydrated Exhibitor</div>';
                    }, 100);
                </script>
            </body>
        </html>
        """)
        monitor = SPAHydrationMonitor(timeout_seconds=2.0)
        ready = monitor.wait_for_hydration(page, candidate_selectors=[".exhibitor-card"])

        assert ready is True
        assert page.locator(".exhibitor-card").count() == 1
        browser.close()


def test_21_spa_hydration_timeout():
    """Returns False when target elements never appear within bounded timeout."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<html><body><div>Empty DOM</div></body></html>")

        monitor = SPAHydrationMonitor(timeout_seconds=0.3)
        ready = monitor.wait_for_hydration(page, candidate_selectors=[".nonexistent-card"])

        assert ready is False
        browser.close()


# ===========================================================================
# 5. Integration, Evidence Preservation & Orchestration Tests
# ===========================================================================

def test_22_preservation_of_existing_records_after_browser_failure():
    """Existing records and partial DOM are preserved even if an interaction raises an error."""
    explorer = InteractiveDOMExplorer()
    mock_page = MagicMock()
    # Emulate page content having extracted cards
    mock_page.content.return_value = """
    <html><body>
        <div class="directory-container">
            <div class="card">
                <h3>Safe Exhibitor</h3>
                <a href="/exhibitors/safe">View Profile</a>
            </div>
            <div class="card">
                <h3>Other Exhibitor</h3>
                <a href="/exhibitors/other">View Profile</a>
            </div>
        </div>
    </body></html>
    """
    # Emulate scroll controller throwing an unexpected error
    with patch.object(explorer.scroll_controller, "execute_virtual_scroll", side_effect=RuntimeError("Browser crashed")):
        res = explorer.explore_directory(mock_page)
        assert len(res.errors) >= 1
        assert "Browser crashed" in res.errors[0]
        # Extracted records from partial DOM are safely preserved
        assert len(res.associations) >= 1
        assert any(a.company_name == "Safe Exhibitor" for a in res.associations)


def test_23_m2_container_matcher_integration():
    """Verifies that InteractiveDOMExplorer uses M2 ContainerMatcher to extract cards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <div class="directory-container">
                    <div class="card">
                        <h3>Acme Industrial Solutions</h3>
                        <p>Booth 401</p>
                        <a href="https://acme.example.com" rel="official">Official Website</a>
                    </div>
                    <div class="card">
                        <h3>Beta Photonics</h3>
                        <a href="/exhibitors/beta">View Profile</a>
                    </div>
                </div>
            </body>
        </html>
        """)
        explorer = InteractiveDOMExplorer()
        res = explorer.explore_directory(page, enable_scroll=False, enable_load_more=False, enable_modals=False)

        assert len(res.associations) == 2
        names = [a.company_name for a in res.associations]
        assert "Acme Industrial Solutions" in names
        assert "Beta Photonics" in names
        browser.close()


def test_24_m4_2_request_accounting_remains_sole_owner_of_network_requests():
    """
    Verifies that M4.3 interactive controllers do not directly call budget.record_data_request.
    Only M4.2 CDP interception owns network billing.
    """
    budget = DualTrackBudget(data_track=DataRequestBudget(max_data_requests=10))
    initial_requests = budget.current_data_requests

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
        <html>
            <body>
                <button onclick="document.body.appendChild(document.createElement('div'))">Load More</button>
            </body>
        </html>
        """)
        controller = LoadMoreController(InteractiveConfig(), budget=budget)
        controller.execute_load_more(page)

        # Budget data requests must remain completely untouched by M4.3 controllers
        assert budget.current_data_requests == initial_requests
        browser.close()


def test_25_overall_execution_deadline_enforcement():
    """Exploration halts when overall deadline expires."""
    config = InteractiveConfig(overall_timeout_seconds=0.2)
    explorer = InteractiveDOMExplorer(config=config)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<div class='card'>Company A</div>")

        past_deadline = time.monotonic() - 0.1
        res = explorer.explore_directory(page, deadline=past_deadline)

        assert res.scroll_iterations == 0
        assert res.load_more_clicks == 0
        browser.close()
