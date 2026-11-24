"""
Milestone 4.3: Generic Interactive Browser Exploration.
Provides virtual scrolling, Load More discovery/interaction, modal exploration,
and SPA hydration monitoring for exhibitor directories without platform-specific hardcoding.
"""

from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from playwright.sync_api import Page, Locator, ElementHandle, TimeoutError as PlaywrightTimeoutError
from bs4 import BeautifulSoup

from app.core.budget import DualTrackBudget
from app.extraction.dom.container_matcher import ContainerMatcher, DOMCardAssociation

logger = logging.getLogger(__name__)

LOAD_MORE_KEYWORDS = [
    "load more", "show more", "view more", "more exhibitors",
    "more companies", "load next", "show more exhibitors", "next page",
    "see more", "display more", "fetch more", "show more results",
    "more results", "load more results",
]

MODAL_TRIGGER_SELECTORS = [
    "[data-bs-toggle='modal']",
    "[data-toggle='modal']",
    "[aria-haspopup='dialog']",
    "button[data-modal-target]",
    "button[data-target]",
    ".modal-trigger",
    ".quick-view-btn",
    "button:has-text('View Profile')",
    "button:has-text('Company Profile')",
    "button:has-text('Quick View')",
    "button:has-text('Details')",
]

MODAL_CONTAINER_SELECTORS = [
    "[role='dialog']",
    ".modal.show",
    ".modal.is-active",
    ".modal.open",
    "dialog[open]",
    "[aria-modal='true']",
]

MODAL_CLOSE_SELECTORS = [
    "button.close",
    "button.btn-close",
    "[data-bs-dismiss='modal']",
    "[data-dismiss='modal']",
    "button[aria-label='Close']",
    "button[aria-label='close']",
    ".modal-close",
]


@dataclass
class InteractiveConfig:
    """Central configuration for M4.3 browser interaction and limits."""
    max_scroll_attempts: int = 10
    max_interaction_attempts: int = 15
    max_modal_samples: int = 5
    dom_plateau_threshold: int = 2
    interaction_timeout_seconds: float = 3.0
    overall_timeout_seconds: float = 30.0
    hydration_timeout_seconds: float = 5.0
    scroll_increment_ratio: float = 0.8


@dataclass
class InteractiveExplorationResult:
    """Aggregated results from generic interactive directory exploration."""
    associations: List[DOMCardAssociation] = field(default_factory=list)
    modal_details: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    scroll_iterations: int = 0
    load_more_clicks: int = 0
    modals_opened: int = 0
    is_plateau_reached: bool = False
    final_dom_html: str = ""
    errors: List[str] = field(default_factory=list)


# ===========================================================================
# 1. SPA Hydration Monitor
# ===========================================================================

class SPAHydrationMonitor:
    """
    Monitors JavaScript SPA directory hydration and readiness in a bounded manner.
    Detects when candidate exhibitor cards appear or DOM mutations settle.
    """

    def __init__(self, timeout_seconds: float = 5.0):
        self.timeout_seconds = timeout_seconds

    def wait_for_hydration(self, page: Page, candidate_selectors: Optional[List[str]] = None) -> bool:
        """
        Waits for candidate directory cards or structural containers to appear.
        Returns True if hydration was observed, False if timeout reached.
        """
        selectors = candidate_selectors or [
            ".exhibitor-card", ".directory-item", "[data-exhibitor-id]",
            "tr.exhibitor-row", ".company-card", "article", ".card",
            "table tbody tr", "ul li",
        ]

        start_time = time.monotonic()
        deadline = start_time + self.timeout_seconds

        while time.monotonic() < deadline:
            for sel in selectors:
                try:
                    count = page.locator(sel).count()
                    if count > 0:
                        return True
                except Exception:
                    pass
            # Short bounded pause checking browser animation frame
            try:
                page.wait_for_timeout(100)
            except Exception:
                break

        return False


# ===========================================================================
# 2. Virtual Scroll Controller
# ===========================================================================

class VirtualScrollController:
    """
    Generic virtual scrolling controller supporting both window-level
    and nested scrollable container scrolling with plateau detection.
    """

    def __init__(
        self,
        config: InteractiveConfig,
        budget: Optional[DualTrackBudget] = None,
    ):
        self.config = config
        self.budget = budget

    def find_scrollable_container(self, page: Page) -> Optional[str]:
        """
        Detects if there is a nested scrollable element with scrollHeight > clientHeight.
        Returns CSS selector if found, else None (indicating document-level scrolling).
        """
        js_find = """
        () => {
            const elements = Array.from(document.querySelectorAll('div, section, main, ul'));
            for (const el of elements) {
                const style = window.getComputedStyle(el);
                const overflowY = style.overflowY;
                if ((overflowY === 'auto' || overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 50) {
                    if (el.id) return '#' + el.id;
                    if (el.className) {
                        const firstClass = el.className.toString().trim().split(/\\s+/)[0];
                        if (firstClass) return '.' + firstClass;
                    }
                    return null;
                }
            }
            return null;
        }
        """
        try:
            return page.evaluate(js_find)
        except Exception:
            return None

    def execute_virtual_scroll(
        self,
        page: Page,
        card_selector: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> Tuple[int, bool]:
        """
        Scrolls incrementally, observes card growth, and detects plateaus.
        Returns (scroll_iterations, is_plateau_reached).
        """
        container_selector = self.find_scrollable_container(page)
        scroll_attempts = 0
        plateau_count = 0
        last_card_count = self._count_cards(page, card_selector)
        last_scroll_pos = -1.0

        effective_deadline = deadline or (time.monotonic() + self.config.overall_timeout_seconds)
        if time.monotonic() >= effective_deadline:
            return 0, False

        while scroll_attempts < self.config.max_scroll_attempts:
            # Check deadline and budget
            if time.monotonic() >= effective_deadline:
                logger.info("Virtual scroll stopped: deadline reached.")
                break
            if self.budget:
                is_exh, _ = self.budget.is_exhausted()
                if is_exh:
                    logger.info("Virtual scroll stopped: budget exhausted.")
                    break

            scroll_attempts += 1

            # Perform scroll
            current_pos, max_scroll = self._scroll_step(page, container_selector)

            # Bounded wait for DOM mutation or render
            try:
                page.wait_for_timeout(200)
            except Exception:
                break

            current_card_count = self._count_cards(page, card_selector)

            # Plateau detection: check if scroll position or card count stopped changing
            no_card_growth = (current_card_count <= last_card_count)
            at_bottom_or_stuck = (current_pos == last_scroll_pos) or (current_pos >= max_scroll - 5)

            if no_card_growth and at_bottom_or_stuck:
                plateau_count += 1
                if plateau_count >= self.config.dom_plateau_threshold:
                    logger.info("Virtual scroll plateau reached after %d attempts.", scroll_attempts)
                    return scroll_attempts, True
            else:
                plateau_count = 0

            last_card_count = current_card_count
            last_scroll_pos = current_pos

        return scroll_attempts, False

    def _scroll_step(self, page: Page, container_selector: Optional[str]) -> Tuple[float, float]:
        """Performs a single incremental scroll step and returns (new_pos, max_scroll)."""
        if container_selector:
            js_scroll = f"""
            () => {{
                const el = document.querySelector('{container_selector}');
                if (!el) return [0, 0];
                const increment = Math.max(300, el.clientHeight * {self.config.scroll_increment_ratio});
                el.scrollTop += increment;
                return [el.scrollTop, el.scrollHeight - el.clientHeight];
            }}
            """
        else:
            js_scroll = f"""
            () => {{
                const increment = Math.max(400, window.innerHeight * {self.config.scroll_increment_ratio});
                window.scrollBy(0, increment);
                const scrollingEl = document.scrollingElement || document.documentElement;
                return [scrollingEl.scrollTop, scrollingEl.scrollHeight - scrollingEl.clientHeight];
            }}
            """
        try:
            res = page.evaluate(js_scroll)
            if isinstance(res, (list, tuple)) and len(res) == 2:
                return float(res[0]), float(res[1])
        except Exception:
            pass
        return 0.0, 0.0

    def _count_cards(self, page: Page, card_selector: Optional[str]) -> int:
        """Counts current cards in DOM using selector or structural heuristics."""
        if card_selector:
            try:
                return page.locator(card_selector).count()
            except Exception:
                pass
        try:
            return page.evaluate("""
            () => {
                const candidates = document.querySelectorAll('.card, .exhibitor-card, tr, li, article');
                return candidates.length;
            }
            """)
        except Exception:
            return 0


# ===========================================================================
# 3. Load More Controller
# ===========================================================================

class LoadMoreController:
    """
    Generic Load More / Show More button discovery and interaction.
    Avoids destructive form submits and non-growth interactions.
    """

    def __init__(
        self,
        config: InteractiveConfig,
        budget: Optional[DualTrackBudget] = None,
    ):
        self.config = config
        self.budget = budget

    def find_load_more_button(self, page: Page) -> Optional[Locator]:
        """
        Discovers generic Load More / Show More buttons using text, accessibility roles, and input buttons.
        Guarantees that form submit buttons and arbitrary external links are excluded.
        """
        for kw in LOAD_MORE_KEYWORDS:
            # 1. Native buttons and elements with role="button"
            loc = page.locator(f"button:has-text('{kw}'), [role='button']:has-text('{kw}')").first
            if self._is_valid_load_more_candidate(loc):
                return loc

            # 2. Case-insensitive text lookup for links styled as buttons
            loc_a = page.locator(f"a:has-text('{kw}')").first
            if self._is_valid_load_more_candidate(loc_a):
                return loc_a

            # 3. Input buttons with value matching keyword
            loc_input = page.locator(f"input[type='button'][value*='{kw}' i], input[type='submit'][value*='{kw}' i]").first
            if self._is_valid_load_more_candidate(loc_input):
                return loc_input

        # 4. Common load-more button IDs and classes
        for sel in [
            "#btnMore", "#loadMore", "#load-more", "#showMore", "#show-more",
            "input#btnMore", "button#btnMore", ".btn-more", ".load-more", ".show-more"
        ]:
            try:
                loc_id = page.locator(sel).first
                if self._is_valid_load_more_candidate(loc_id):
                    return loc_id
            except Exception:
                pass

        return None

    def _is_valid_load_more_candidate(self, locator: Locator) -> bool:
        """Validates that candidate is visible, enabled, and non-destructive."""
        try:
            if locator.count() == 0:
                return False
            if not locator.is_visible():
                return False
            if locator.is_disabled():
                return False

            # Check tag and type to avoid form submits
            tag_name = locator.evaluate("el => el.tagName.toLowerCase()")
            elem_type = locator.evaluate("el => el.getAttribute('type') || ''").lower()

            if elem_type == "submit":
                # Exclude form submissions
                return False

            # Exclude search or contact form buttons
            form_parent = locator.evaluate("el => Boolean(el.closest('form'))")
            if form_parent and elem_type in {"submit", "reset"}:
                return False

            # Exclude external links
            if tag_name == "a":
                href = locator.evaluate("el => el.getAttribute('href') || ''")
                target = locator.evaluate("el => el.getAttribute('target') || ''")
                if target == "_blank" or href.startswith(("http://", "https://")):
                    return False

            return True
        except Exception:
            return False

    def execute_load_more(
        self,
        page: Page,
        card_selector: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> Tuple[int, bool]:
        """
        Interacts with Load More controls iteratively until exhausted or plateau reached.
        Returns (click_count, is_plateau_reached).
        """
        clicks = 0
        plateau_count = 0
        last_card_count = self._count_cards(page, card_selector)
        effective_deadline = deadline or (time.monotonic() + self.config.overall_timeout_seconds)
        if time.monotonic() >= effective_deadline:
            return 0, False

        while clicks < self.config.max_interaction_attempts:
            if time.monotonic() >= effective_deadline:
                break
            if self.budget:
                is_exh, _ = self.budget.is_exhausted()
                if is_exh:
                    break

            btn = self.find_load_more_button(page)
            if not btn:
                break

            try:
                # Scroll into view and click
                btn.scroll_into_view_if_needed(timeout=1000)
                btn.click(timeout=2000)
                clicks += 1
            except Exception as exc:
                logger.debug("Load More click failed: %s", exc)
                break

            # Bounded wait for new elements
            try:
                page.wait_for_timeout(300)
            except Exception:
                break

            current_card_count = self._count_cards(page, card_selector)

            if current_card_count <= last_card_count:
                plateau_count += 1
                if plateau_count >= self.config.dom_plateau_threshold:
                    logger.info("Load more plateau reached after %d clicks.", clicks)
                    return clicks, True
            else:
                plateau_count = 0

            last_card_count = current_card_count

        return clicks, False

    def _count_cards(self, page: Page, card_selector: Optional[str]) -> int:
        if card_selector:
            try:
                return page.locator(card_selector).count()
            except Exception:
                pass
        try:
            return page.evaluate("() => document.querySelectorAll('.card, .exhibitor-card, tr, li, article').length")
        except Exception:
            return 0


# ===========================================================================
# 4. Modal Detail Controller
# ===========================================================================

class ModalDetailController:
    """
    Generic representative modal explorer.
    Detects cards with modal triggers, opens up to max_modal_samples, extracts content,
    and reliably closes modals with Escape fallback.
    """

    def __init__(
        self,
        config: InteractiveConfig,
        matcher: Optional[ContainerMatcher] = None,
        base_url: str = "http://localhost",
    ):
        self.config = config
        self.base_url = base_url
        self.matcher = matcher or ContainerMatcher(base_url=base_url)

    def explore_modals(
        self,
        page: Page,
        max_samples: Optional[int] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Explores representative modal dialogs up to max_samples (default budget.max_modal_samples).
        Returns mapping: {company_name: {"html": ..., "associations": ..., "details": ...}}.
        """
        limit = max_samples or self.config.max_modal_samples
        results: Dict[str, Dict[str, Any]] = {}
        processed_triggers: Set[str] = set()

        triggers = self._find_modal_triggers(page)

        for trigger in triggers:
            if len(results) >= limit:
                break

            trigger_id = self._get_trigger_fingerprint(trigger)
            if trigger_id in processed_triggers:
                continue
            processed_triggers.add(trigger_id)

            modal_data = self._open_and_extract_modal(page, trigger)
            if modal_data:
                name = modal_data.get("company_name") or f"modal_sample_{len(results) + 1}"
                key = name if name not in results else f"{name}_{len(results) + 1}"
                results[key] = modal_data

        return results

    def _find_modal_triggers(self, page: Page) -> List[Locator]:
        """Discovers interactive elements that trigger modal dialogs without duplicates."""
        combined_selector = ", ".join(MODAL_TRIGGER_SELECTORS)
        candidate_locators: List[Locator] = []
        try:
            loc = page.locator(combined_selector)
            count = loc.count()
            for i in range(min(count, 15)):
                item = loc.nth(i)
                if item.is_visible():
                    candidate_locators.append(item)
        except Exception:
            pass
        return candidate_locators

    def _get_trigger_fingerprint(self, trigger: Locator) -> str:
        try:
            text = trigger.inner_text(timeout=500).strip()
            attr = trigger.evaluate("el => el.id || el.getAttribute('data-target') || el.getAttribute('data-bs-target') || ''")
            return f"{text}:{attr}"
        except Exception:
            return str(time.time())

    def _open_and_extract_modal(self, page: Page, trigger: Locator) -> Optional[Dict[str, Any]]:
        """Opens a modal, extracts rendered content, and closes it reliably."""
        opened = False
        try:
            trigger.scroll_into_view_if_needed(timeout=1000)
            trigger.click(timeout=1500)
            opened = True
        except Exception as exc:
            logger.debug("Failed to click modal trigger: %s", exc)
            return None

        # Wait bounded for modal dialog
        modal_elem = None
        for sel in MODAL_CONTAINER_SELECTORS:
            try:
                candidate = page.locator(sel).first
                if candidate.is_visible():
                    modal_elem = candidate
                    break
            except Exception:
                pass

        if not modal_elem:
            # Modal didn't open; ensure state is clean
            return None

        data: Optional[Dict[str, Any]] = None
        try:
            html = modal_elem.inner_html(timeout=1000)
            text = modal_elem.inner_text(timeout=1000)

            # Extract structured associations via M2 ContainerMatcher
            associations = self.matcher.extract_associations(html)
            company_name = associations[0].company_name if associations else self._extract_header_title(modal_elem)

            data = {
                "company_name": company_name,
                "html": html,
                "text": text,
                "associations": associations,
            }
        except Exception as exc:
            logger.debug("Error extracting modal content: %s", exc)
        finally:
            self._close_modal_reliably(page, modal_elem)

        return data

    def _close_modal_reliably(self, page: Page, modal_elem: Optional[Locator]) -> None:
        """Closes modal via close buttons with keyboard Escape fallback."""
        closed = False

        # Attempt 1: Click close button inside modal
        if modal_elem:
            for sel in MODAL_CLOSE_SELECTORS:
                try:
                    close_btn = modal_elem.locator(sel).first
                    if close_btn.is_visible():
                        close_btn.click(timeout=1000)
                        closed = True
                        break
                except Exception:
                    pass

        # Attempt 2: Keyboard Escape fallback
        if not closed:
            try:
                page.keyboard.press("Escape")
                closed = True
            except Exception:
                pass

        # Bounded wait for modal to hide
        try:
            page.wait_for_timeout(200)
        except Exception:
            pass

    def _extract_header_title(self, modal_elem: Locator) -> str:
        """Extracts modal header title text fallback."""
        for title_sel in ["h1", "h2", "h3", ".modal-title", "[role='heading']"]:
            try:
                t = modal_elem.locator(title_sel).first
                if t.is_visible():
                    text = t.inner_text(timeout=500).strip()
                    if text:
                        return text
            except Exception:
                pass
        return "Unknown Exhibitor"


# ===========================================================================
# 5. Interactive DOM Explorer (Orchestrator)
# ===========================================================================

class InteractiveDOMExplorer:
    """
    Central coordinator orchestrating SPA hydration monitoring, virtual scrolling,
    Load More expansion, and modal exploration while respecting resource budgets.
    """

    def __init__(
        self,
        budget: Optional[DualTrackBudget] = None,
        config: Optional[InteractiveConfig] = None,
        matcher: Optional[ContainerMatcher] = None,
        base_url: str = "http://localhost",
    ):
        self.budget = budget or DualTrackBudget()
        self.config = config or InteractiveConfig(
            max_modal_samples=self.budget.max_modal_samples
        )
        self.base_url = base_url
        self.matcher = matcher or ContainerMatcher(base_url=base_url)

        self.hydration_monitor = SPAHydrationMonitor(timeout_seconds=self.config.hydration_timeout_seconds)
        self.scroll_controller = VirtualScrollController(config=self.config, budget=self.budget)
        self.load_more_controller = LoadMoreController(config=self.config, budget=self.budget)
        self.modal_controller = ModalDetailController(config=self.config, matcher=self.matcher, base_url=base_url)

    def explore_directory(
        self,
        page: Page,
        enable_scroll: bool = True,
        enable_load_more: bool = True,
        enable_modals: bool = True,
        deadline: Optional[float] = None,
    ) -> InteractiveExplorationResult:
        """
        Executes unified generic interactive exploration on an active page.
        Returns InteractiveExplorationResult with deduplicated card associations.
        """
        start_time = time.monotonic()
        effective_deadline = deadline or (start_time + self.config.overall_timeout_seconds)
        result = InteractiveExplorationResult()

        if time.monotonic() >= effective_deadline:
            return result

        try:
            # 1. Bounded SPA Hydration Wait
            self.hydration_monitor.wait_for_hydration(page)

            # 2. Virtual Scrolling
            if enable_scroll:
                scroll_iters, scroll_plateau = self.scroll_controller.execute_virtual_scroll(
                    page, deadline=effective_deadline
                )
                result.scroll_iterations = scroll_iters
                if scroll_plateau:
                    result.is_plateau_reached = True

            # 3. Load More Interaction
            if enable_load_more and time.monotonic() < effective_deadline:
                lm_clicks, lm_plateau = self.load_more_controller.execute_load_more(
                    page, deadline=effective_deadline
                )
                result.load_more_clicks = lm_clicks
                if lm_plateau:
                    result.is_plateau_reached = True

            # 4. Modal Exploration
            if enable_modals and time.monotonic() < effective_deadline:
                modal_data = self.modal_controller.explore_modals(
                    page, max_samples=self.config.max_modal_samples
                )
                result.modal_details = modal_data
                result.modals_opened = len(modal_data)

            # 5. Final DOM Extraction & Deduplication via M2 ContainerMatcher
            result.final_dom_html = page.content()
            raw_associations = self.matcher.extract_associations(result.final_dom_html)

            # Deduplicate associations while preserving first seen
            seen_companies: Set[str] = set()
            deduped_associations: List[DOMCardAssociation] = []
            for assoc in raw_associations:
                norm_name = assoc.company_name.lower().strip()
                if norm_name and norm_name not in seen_companies:
                    seen_companies.add(norm_name)
                    deduped_associations.append(assoc)

            result.associations = deduped_associations

        except Exception as exc:
            logger.error("Error during interactive directory exploration: %s", exc)
            result.errors.append(str(exc))
            # Preserve partial DOM content on failure
            try:
                result.final_dom_html = page.content()
                raw_associations = self.matcher.extract_associations(result.final_dom_html)
                seen_companies = set()
                deduped = []
                for assoc in raw_associations:
                    norm = assoc.company_name.lower().strip()
                    if norm and norm not in seen_companies:
                        seen_companies.add(norm)
                        deduped.append(assoc)
                result.associations = deduped
            except Exception:
                pass

        return result
