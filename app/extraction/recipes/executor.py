"""
Deterministic Recipe Execution Engine.
Executes recipe configurations against target URLs using BeautifulSoup / Scrapling
with support for container matching, attribute extraction, deduplication, and pagination.
"""

import logging
import time
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from app.browser.client import BrowserClient
from app.discovery.http import fetch_url
from app.extraction.recipes.models import (
    AttributeType,
    PaginationType,
    RecipeConfig,
    RecipeExecutionResult,
)

logger = logging.getLogger(__name__)


class RecipeExecutor:
    """Executes scraping recipes with full field mapping and pagination support."""

    def __init__(self, use_browser: bool = False, headless: bool = True):
        self.use_browser = use_browser
        self.headless = headless

    def _fetch_html(self, url: str) -> str:
        """Fetches page HTML using BrowserClient or secure HTTP client."""
        if self.use_browser:
            try:
                browser = BrowserClient(headless=self.headless)
                res = browser.render(url)
                if res.ok and res.rendered_html:
                    return res.rendered_html
            except Exception as e:
                logger.warning(f"Browser rendering failed for {url}: {e}, falling back to HTTP fetch.")

        res = fetch_url(url)
        return res.text if hasattr(res, "text") else str(res.content, "utf-8", errors="replace")

    def extract_from_html(self, html: str, recipe: RecipeConfig, base_url: str) -> list[dict[str, Any]]:
        """Extracts records from raw HTML according to recipe rules."""
        soup = BeautifulSoup(html, "html.parser")
        records: list[dict[str, Any]] = []

        # Find all container elements
        try:
            containers = soup.select(recipe.container_selector)
        except Exception as e:
            logger.error(f"Invalid container selector '{recipe.container_selector}': {e}")
            return []

        for idx, container in enumerate(containers):
            record: dict[str, Any] = {}
            has_required = True

            for field_rule in recipe.fields:
                val = None
                try:
                    target_el = container.select_one(field_rule.selector)
                    if target_el:
                        if field_rule.attribute == AttributeType.HREF:
                            raw_href = target_el.get("href", "")
                            if raw_href:
                                val = urljoin(base_url, raw_href.strip())
                        elif field_rule.attribute == AttributeType.SRC:
                            raw_src = target_el.get("src", "")
                            if raw_src:
                                val = urljoin(base_url, raw_src.strip())
                        elif field_rule.attribute == AttributeType.VALUE:
                            val = target_el.get("value", "").strip()
                        elif field_rule.attribute == AttributeType.HTML:
                            val = str(target_el)
                        else:  # TEXT
                            val = target_el.get_text(" ", strip=True)
                except Exception as e:
                    logger.debug(f"Selector '{field_rule.selector}' failed on item {idx}: {e}")

                if not val and field_rule.default_value:
                    val = field_rule.default_value

                if field_rule.required and not val:
                    has_required = False
                    break

                record[field_rule.name] = val or ""

            if has_required and record:
                records.append(record)

        return records

    def execute(self, recipe: RecipeConfig, override_url: Optional[str] = None) -> RecipeExecutionResult:
        """Executes the complete recipe pipeline including pagination and deduplication."""
        start_time = time.perf_counter()
        target_url = override_url or recipe.target_url
        all_records: list[dict[str, Any]] = []
        errors: list[str] = []
        current_url = target_url
        pages_scraped = 0
        seen_keys: set[str] = set()

        max_pages = recipe.pagination.max_pages if recipe.pagination.type != PaginationType.NONE else 1

        for page_num in range(1, max_pages + 1):
            pages_scraped += 1
            try:
                html = self._fetch_html(current_url)
                page_records = self.extract_from_html(html, recipe, current_url)

                new_records_count = 0
                for r in page_records:
                    # Deduplicate using company_name or first available key
                    key = str(r.get("company_name") or r.get("title") or r.get("name") or list(r.values())[0] if r else "")
                    if key and key in seen_keys:
                        continue
                    if key:
                        seen_keys.add(key)
                    all_records.append(r)
                    new_records_count += 1

                # Stop if no new records found
                if new_records_count == 0 and page_num > 1:
                    break

                # Handle pagination to next URL if configured
                if recipe.pagination.type == PaginationType.CLICK_NEXT and recipe.pagination.next_selector:
                    soup = BeautifulSoup(html, "html.parser")
                    next_btn = soup.select_one(recipe.pagination.next_selector)
                    if next_btn and next_btn.get("href"):
                        current_url = urljoin(current_url, next_btn["href"])
                    else:
                        break  # No next page button found
                else:
                    break

                time.sleep(recipe.pagination.wait_seconds)

            except Exception as e:
                err_msg = f"Error scraping page {page_num} ({current_url}): {e}"
                logger.error(err_msg)
                errors.append(err_msg)
                break

        duration = round(time.perf_counter() - start_time, 2)
        return RecipeExecutionResult(
            recipe_id=recipe.recipe_id,
            target_url=target_url,
            success=len(all_records) > 0,
            total_records=len(all_records),
            pages_scraped=pages_scraped,
            duration_seconds=duration,
            records=all_records,
            errors=errors,
        )
