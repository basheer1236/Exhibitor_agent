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
    max_scroll_attempts: int = 100
    max_interaction_attempts: int = 15
    max_modal_samples: int = 5
    dom_plateau_threshold: int = 2
    interaction_timeout_seconds: float = 3.0
    overall_timeout_seconds: float = 120.0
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
    modals_discovered: int = 0
    pages_visited: int = 1
    page_html_snapshots: List[str] = field(default_factory=list)
    is_plateau_reached: bool = False
    scroll_limit_reached: bool = False
    load_more_limit_reached: bool = False
    modal_limit_reached: bool = False
    click_pagination_limit_reached: bool = False
    stopping_reason: str = "NATURAL_COMPLETION"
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
        self.last_stop_reason: str = "NOT_RUN"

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
            self.last_stop_reason = "DEADLINE_REACHED"
            return 0, False

        self.last_stop_reason = "MAX_SCROLL_ATTEMPTS_REACHED"
        while scroll_attempts < self.config.max_scroll_attempts:
            # Check deadline and budget
            if time.monotonic() >= effective_deadline:
                logger.info("Virtual scroll stopped: deadline reached.")
                self.last_stop_reason = "DEADLINE_REACHED"
                break
            if self.budget:
                is_exh, _ = self.budget.is_exhausted()
                if is_exh:
                    logger.info("Virtual scroll stopped: budget exhausted.")
                    self.last_stop_reason = "BUDGET_EXHAUSTED"
                    break

            scroll_attempts += 1

            # Perform scroll
            current_pos, max_scroll = self._scroll_step(page, container_selector)

            # Bounded wait for DOM mutation or render
            try:
                page.wait_for_timeout(200)
            except Exception:
                self.last_stop_reason = "ERROR"
                break

            current_card_count = self._count_cards(page, card_selector)

            # Plateau detection: check if scroll position or card count stopped changing
            no_card_growth = (current_card_count <= last_card_count)
            at_bottom_or_stuck = (current_pos == last_scroll_pos) or (current_pos >= max_scroll - 5)

            if no_card_growth and at_bottom_or_stuck:
                plateau_count += 1
                if plateau_count >= self.config.dom_plateau_threshold:
                    logger.info("Virtual scroll plateau reached after %d attempts.", scroll_attempts)
                    self.last_stop_reason = "PLATEAU_REACHED"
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
        self.last_stop_reason: str = "NOT_RUN"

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
            self.last_stop_reason = "DEADLINE_REACHED"
            return 0, False

        self.last_stop_reason = "MAX_INTERACTION_ATTEMPTS_REACHED"
        while clicks < self.config.max_interaction_attempts:
            if time.monotonic() >= effective_deadline:
                self.last_stop_reason = "DEADLINE_REACHED"
                break
            if self.budget:
                is_exh, _ = self.budget.is_exhausted()
                if is_exh:
                    self.last_stop_reason = "BUDGET_EXHAUSTED"
                    break

            btn = self.find_load_more_button(page)
            if not btn:
                self.last_stop_reason = "NO_MORE_BUTTON"
                break

            try:
                # Scroll into view and click
                btn.scroll_into_view_if_needed(timeout=1000)
                btn.click(timeout=2000)
                clicks += 1
            except Exception as exc:
                logger.debug("Load More click failed: %s", exc)
                self.last_stop_reason = "CLICK_FAILED"
                break

            # Bounded wait for new elements
            try:
                page.wait_for_timeout(300)
            except Exception:
                self.last_stop_reason = "ERROR"
                break

            current_card_count = self._count_cards(page, card_selector)

            if current_card_count <= last_card_count:
                plateau_count += 1
                if plateau_count >= self.config.dom_plateau_threshold:
                    logger.info("Load more plateau reached after %d clicks.", clicks)
                    self.last_stop_reason = "PLATEAU_REACHED"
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
        self.last_triggers_found: int = 0
        self.last_modal_limit_reached: bool = False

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
        self.last_triggers_found = 0
        self.last_modal_limit_reached = False

        triggers = self._find_modal_triggers(page)
        discovered_count = getattr(self, "_last_raw_trigger_count", 0)
        self.last_triggers_found = max(len(triggers), discovered_count)

        for trigger in triggers:
            if len(results) >= limit:
                self.last_modal_limit_reached = True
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

        if not self.last_modal_limit_reached and self.last_triggers_found > limit and len(results) >= limit:
            self.last_modal_limit_reached = True

        return results

    def _find_modal_triggers(self, page: Page) -> List[Locator]:
        """Discovers interactive elements that trigger modal dialogs without duplicates."""
        combined_selector = ", ".join(MODAL_TRIGGER_SELECTORS)
        candidate_locators: List[Locator] = []
        self._last_raw_trigger_count = 0
        try:
            loc = page.locator(combined_selector)
            count = loc.count()
            self._last_raw_trigger_count = count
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


class ClickPaginationController:
    """
    Generic JS click-pagination controller for numbered/Next-button paginators
    where clicking advances pages by replacing cards in-place (e.g. '< 1 2 3 ... 20 >').
    Captures each page's DOM snapshot and guards against duplicate-page loops.
    """

    def __init__(
        self,
        config: InteractiveConfig,
        budget: Optional[DualTrackBudget] = None,
    ):
        self.config = config
        self.budget = budget
        self.last_stop_reason: str = "NOT_RUN"

    def _is_usable_control(self, loc: Locator) -> bool:
        try:
            cnt = loc.count()
            if not isinstance(cnt, int) or cnt <= 0:
                return False
            vis = loc.is_visible()
            if not isinstance(vis, bool) or not vis:
                return False
            dis = loc.is_disabled()
            if isinstance(dis, bool) and dis:
                return False
            aria_dis = loc.get_attribute("aria-disabled")
            if isinstance(aria_dis, str) and aria_dis.strip().lower() == "true":
                return False
            return True
        except Exception:
            return False

    def find_next_page_control(self, page: Page, current_page: int) -> Optional[Locator]:
        """Locate a visible, enabled Next-page button or sequential page number button."""
        next_selectors = [
            "nav[aria-label*='pagination' i] button[aria-label*='next' i]",
            ".pagination button[aria-label*='next' i]",
            "[class*='pagination' i] button[aria-label*='next' i]",
            "button[aria-label*='next' i]",
            "a[aria-label*='next' i]",
            "[role='button'][aria-label*='next' i]",
            "nav[aria-label*='pagination' i] button:has-text('›')",
            "nav[aria-label*='pagination' i] button:has-text('»')",
            "nav[aria-label*='pagination' i] button:has-text('>')",
            ".pagination button:has-text('›')",
            ".pagination button:has-text('>')",
            "[class*='pagination' i] button:has-text('›')",
            "[class*='pagination' i] button:has-text('>')",
            "[class*='pagination' i] a:has-text('›')",
            "[class*='pagination' i] a:has-text('>')",
            "[class*='pagination' i] a:has-text('Next')",
            "a.next:has-text('Next')",
            "button:has-text('Next')",
        ]
        for sel in next_selectors:
            try:
                loc = page.locator(sel).first
                if self._is_usable_control(loc):
                    return loc
            except Exception:
                continue

        # Fallback: numbered page button for (current_page + 1) inside a pagination container
        next_num = str(current_page + 1)
        for container_sel in [
            "nav[aria-label*='pagination' i] button",
            "nav[aria-label*='pagination' i] a",
            ".pagination button",
            ".pagination a",
            "[class*='pagination' i] button",
            "[class*='pagination' i] a",
        ]:
            try:
                group = page.locator(container_sel)
                cnt = group.count()
                if not isinstance(cnt, int) or cnt <= 0:
                    continue
                for i in range(min(cnt, 25)):
                    item = group.nth(i)
                    txt = item.inner_text(timeout=300).strip()
                    if txt == next_num and self._is_usable_control(item):
                        return item
            except Exception:
                continue
        return None

    def _get_page_signature(self, page: Page) -> str:
        try:
            sig = page.evaluate("""
            () => {
                const cards = document.querySelectorAll('.card, .exhibitor-card, [class*="exhibitor"], [class*="card"], tr, article');
                const texts = [];
                for (let i = 0; i < Math.min(cards.length, 5); i++) {
                    const t = (cards[i].innerText || '').trim().slice(0, 80);
                    if (t) texts.push(t);
                }
                const last = cards.length > 0 ? (cards[cards.length - 1].innerText || '').trim().slice(0, 80) : '';
                return cards.length + '|' + texts.join('||') + '|' + last;
            }
            """)
            if isinstance(sig, str) and sig:
                return sig
        except Exception:
            pass
        try:
            html = page.content()
            return str(hash(html[:8000])) if isinstance(html, str) else ""
        except Exception:
            return ""

    def execute_click_pagination(
        self,
        page: Page,
        max_pages: int = 20,
        deadline: Optional[float] = None,
        job_id: Optional[str] = None,
    ) -> Tuple[List[str], int, bool]:
        """
        Advance through JS click-based pages up to max_pages.
        Returns (page_html_snapshots, pages_visited, limit_reached).
        """
        from app.core.progress import progress_tracker

        snapshots: List[str] = []
        try:
            first_html = page.content()
            if isinstance(first_html, str) and first_html:
                snapshots.append(first_html)
        except Exception:
            return snapshots, 0, False

        pages_visited = 1
        seen_sigs: Set[str] = set()
        prev_sig = self._get_page_signature(page)
        if prev_sig:
            seen_sigs.add(prev_sig)

        effective_deadline = deadline or (time.monotonic() + max(self.config.overall_timeout_seconds, 60.0))
        self.last_stop_reason = "NO_NEXT_PAGE"

        while pages_visited < max_pages:
            if time.monotonic() >= effective_deadline:
                self.last_stop_reason = "DEADLINE_REACHED"
                return snapshots, pages_visited, True
            if progress_tracker.is_cancelled(job_id):
                self.last_stop_reason = "CANCELLED"
                return snapshots, pages_visited, False
            if self.budget:
                is_exh, _ = self.budget.is_exhausted()
                if is_exh:
                    self.last_stop_reason = "BUDGET_EXHAUSTED"
                    return snapshots, pages_visited, True

            next_btn = self.find_next_page_control(page, pages_visited)
            if not next_btn:
                self.last_stop_reason = "NO_NEXT_PAGE"
                return snapshots, pages_visited, False

            try:
                next_btn.scroll_into_view_if_needed(timeout=1000)
                next_btn.click(timeout=2000)
            except Exception as exc:
                logger.debug("Click pagination failed on page %d: %s", pages_visited, exc)
                self.last_stop_reason = "CLICK_FAILED"
                return snapshots, pages_visited, False

            # Poll briefly until DOM content updates (up to ~2.0s)
            new_sig = prev_sig
            for _ in range(8):
                try:
                    page.wait_for_timeout(250)
                except Exception:
                    break
                cand_sig = self._get_page_signature(page)
                if cand_sig and cand_sig != prev_sig:
                    new_sig = cand_sig
                    break

            if not new_sig or new_sig in seen_sigs:
                self.last_stop_reason = "DUPLICATE_PAGE_OR_END"
                return snapshots, pages_visited, False

            seen_sigs.add(new_sig)
            prev_sig = new_sig
            try:
                page_html = page.content()
                if isinstance(page_html, str) and page_html:
                    snapshots.append(page_html)
            except Exception:
                break
            pages_visited += 1

        if self.find_next_page_control(page, pages_visited) is not None:
            self.last_stop_reason = "MAX_PAGES_REACHED"
            return snapshots, pages_visited, True

        self.last_stop_reason = "NO_NEXT_PAGE"
        return snapshots, pages_visited, False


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
        self.click_pagination_controller = ClickPaginationController(config=self.config, budget=self.budget)

    def explore_directory(
        self,
        page: Page,
        enable_scroll: bool = True,
        enable_load_more: bool = True,
        enable_modals: bool = True,
        deadline: Optional[float] = None,
        extract_associations: bool = True,
        enable_click_pagination: bool = True,
        max_pagination_pages: Optional[int] = None,
        job_id: Optional[str] = None,
    ) -> InteractiveExplorationResult:
        """
        Executes unified generic interactive exploration on an active page.
        Returns InteractiveExplorationResult with deduplicated card associations.
        """
        start_time = time.monotonic()
        effective_deadline = deadline or (start_time + self.config.overall_timeout_seconds)
        result = InteractiveExplorationResult()

        if time.monotonic() >= effective_deadline:
            result.stopping_reason = "DEADLINE_REACHED"
            return result

        stop_reasons: List[str] = []
        try:
            # 1. Bounded SPA Hydration Wait
            self.hydration_monitor.wait_for_hydration(page)

            # 2. Virtual Scrolling (do not penalize paginated directories with SCROLL:MAX_SCROLL_ATTEMPTS_REACHED)
            has_click_pagination = (
                enable_click_pagination
                and self.click_pagination_controller.find_next_page_control(page, 1) is not None
            )
            if enable_scroll and not has_click_pagination:
                scroll_iters, scroll_plateau = self.scroll_controller.execute_virtual_scroll(
                    page, deadline=effective_deadline
                )
                result.scroll_iterations = scroll_iters
                if scroll_plateau:
                    result.is_plateau_reached = True
                scroll_reason = getattr(self.scroll_controller, "last_stop_reason", "NOT_RUN")
                if not scroll_plateau and (
                    scroll_reason in {"MAX_SCROLL_ATTEMPTS_REACHED", "DEADLINE_REACHED", "BUDGET_EXHAUSTED"}
                    and scroll_iters >= self.config.max_scroll_attempts
                ) or scroll_reason in {"DEADLINE_REACHED", "BUDGET_EXHAUSTED"}:
                    if scroll_reason == "MAX_SCROLL_ATTEMPTS_REACHED":
                        result.scroll_limit_reached = True
                    stop_reasons.append(f"SCROLL:{scroll_reason}")

            # 3. Load More Interaction
            if enable_load_more and time.monotonic() < effective_deadline:
                lm_clicks, lm_plateau = self.load_more_controller.execute_load_more(
                    page, deadline=effective_deadline
                )
                result.load_more_clicks = lm_clicks
                if lm_plateau:
                    result.is_plateau_reached = True
                lm_reason = getattr(self.load_more_controller, "last_stop_reason", "NOT_RUN")
                if not lm_plateau and (
                    (lm_reason == "MAX_INTERACTION_ATTEMPTS_REACHED" and lm_clicks >= self.config.max_interaction_attempts)
                    or lm_reason in {"DEADLINE_REACHED", "BUDGET_EXHAUSTED"}
                ):
                    if lm_reason == "MAX_INTERACTION_ATTEMPTS_REACHED":
                        result.load_more_limit_reached = True
                    stop_reasons.append(f"LOAD_MORE:{lm_reason}")

            # 4. Click-based Numbered / Next-Button Pagination (when Load More didn't append)
            if enable_click_pagination and result.load_more_clicks == 0 and time.monotonic() < effective_deadline:
                max_p = max_pagination_pages or (self.budget.max_pages if self.budget else 20)
                if self.click_pagination_controller.find_next_page_control(page, 1) is not None:
                    pagination_deadline = max(effective_deadline, time.monotonic() + min(max_p * 8.0, 180.0))
                    snapshots, pages_visited, cp_limited = self.click_pagination_controller.execute_click_pagination(
                        page,
                        max_pages=max_p,
                        deadline=pagination_deadline,
                        job_id=job_id,
                    )
                    result.page_html_snapshots = snapshots
                    result.pages_visited = pages_visited
                    result.click_pagination_limit_reached = cp_limited
                    cp_reason = getattr(self.click_pagination_controller, "last_stop_reason", "NOT_RUN")
                    if cp_limited:
                        stop_reasons.append(f"CLICK_PAGINATION:{cp_reason}")

            # 5. Modal Exploration
            if enable_modals and time.monotonic() < effective_deadline:
                modal_data = self.modal_controller.explore_modals(
                    page, max_samples=self.config.max_modal_samples
                )
                result.modal_details = modal_data
                result.modals_opened = len(modal_data)
                result.modals_discovered = getattr(self.modal_controller, "last_triggers_found", len(modal_data))
                result.modal_limit_reached = bool(getattr(self.modal_controller, "last_modal_limit_reached", False))
                if result.modal_limit_reached:
                    stop_reasons.append(
                        f"MODAL_SAMPLE_LIMIT_REACHED ({result.modals_opened}/{result.modals_discovered})"
                    )

            if stop_reasons:
                result.stopping_reason = "; ".join(stop_reasons)
            elif result.is_plateau_reached:
                result.stopping_reason = "PLATEAU_REACHED"
            else:
                result.stopping_reason = "NATURAL_COMPLETION"

            # 5. Final DOM Extraction & Deduplication via M2 ContainerMatcher
            result.final_dom_html = page.content()
            if extract_associations:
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
