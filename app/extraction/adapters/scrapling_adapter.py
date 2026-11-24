"""
Scrapling-based HTML extractor adapter.

Uses scrapling.Selector strictly as an in-memory DOM parser executed inside
the process-isolated ParserWorkerPool. Zero network fetching is performed.
All network operations, DNS validation, and HTTP security remain exclusively in Agent 1.
"""

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from scrapling import Selector

from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.process_worker import ParserWorkerPool
from app.extraction.detail_enricher import _is_external_company_website
from app.extraction.html_records import (
    BOOTH_REGEX,
    EMAIL_REGEX,
    HALL_REGEX,
    PHONE_REGEX,
    _is_valid_company_name,
)
from app.models.exhibitor import ExhibitorRecord

logger = logging.getLogger(__name__)

DETAIL_PATH_KEYWORDS = (
    "/co/", "/co?", "/exhibitor/", "/exhibitors/", "/company/", "/companies/",
    "/profile/", "/stand/", "/booth/", "/detail/", "/exhibitorcompany",
    "/exhibitor-detail/", "/exhibitor-details/",
)


def _clean_text(val: Optional[str]) -> str:
    if not val:
        return ""
    return " ".join(val.strip().split())


def _parse_scrapling_internal(html: str, source_url: str) -> List[Dict[str, Any]]:
    """
    In-memory DOM extraction engine using Scrapling Selector.
    Strictly offline; operates exclusively on the provided HTML string.
    Returns serializable record dictionaries conforming to WorkerRecordDict.
    """
    if not html or not html.strip():
        return []

    selector = Selector(html)
    base_host = urlparse(source_url).netloc.lower()
    raw_records: List[Dict[str, Any]] = []

    # ----------------------------------------------------------------------
    # Strategy 1: Card / Container elements
    # ----------------------------------------------------------------------
    candidate_cards = []

    # 1a. Semantic articles
    articles = selector.css("article")
    if len(articles) >= 2:
        candidate_cards = articles

    # 1b. Common card CSS selectors
    if not candidate_cards:
        card_selectors = [
            ".exhibitor-card",
            ".exhibitor-item",
            ".ex-card",
            "[class*='exhibitor-search-result-item']",
            "[class*='search-result-item']",
            "[class*='exhibitor-card']",
            "[class*='exhibitor-item']",
            "[class*='company-card']",
            "[class*='company-item']",
            "[class*='directory-item']",
            "[class*='directory-card']",
            ".jet-listing-grid__item",
            "[class*='feature-block']",
            "[class*='inner-box']",
            "[class*='card']",
        ]
        for sel in card_selectors:
            found = selector.css(sel)
            if len(found) >= 2:
                filtered = []
                for el in found:
                    cls = el.attrib.get("class", "").lower()
                    if any(k in cls for k in ["advertising", "billboard", "adbox", "sidebar"]):
                        continue
                    filtered.append(el)
                if len(filtered) >= 2:
                    candidate_cards = filtered
                    break

    for card in candidate_cards:
        card_text = _clean_text(card.get_all_text())
        if not card_text:
            continue

        # 1. Company Name Extraction
        company_name: Optional[str] = None

        # Check explicit headings
        headings = card.css("h1, h2, h3, h4, h5, h6")
        for h in headings:
            h_text = _clean_text(h.get_all_text())
            if _is_valid_company_name(h_text):
                company_name = h_text
                break

        # Check company/title classes
        if not company_name:
            for title_el in card.css("[class*='company-name'], [class*='title'], [class*='name']"):
                t_text = _clean_text(title_el.get_all_text())
                if _is_valid_company_name(t_text):
                    company_name = t_text
                    break

        # Check anchor text
        if not company_name:
            for a_el in card.css("a"):
                a_text = _clean_text(a_el.get_all_text())
                if _is_valid_company_name(a_text):
                    company_name = a_text
                    break

        if not company_name:
            continue

        # 2. Hall & Booth
        hall: Optional[str] = None
        booth: Optional[str] = None

        hm = HALL_REGEX.search(card_text)
        if hm and hm.group(1).lower() not in {"details", "detail", "info", "information", "no", "number", "location"}:
            hall = hm.group(1).strip()

        bm = BOOTH_REGEX.search(card_text)
        if bm and bm.group(1).lower() not in {"details", "detail", "info", "information", "no", "number", "location", "space"}:
            booth = bm.group(1).strip()

        # Check dedicated hall/booth elements
        if not hall:
            for h_el in card.css(".hall, [class*='hall']"):
                ht = _clean_text(h_el.get_all_text())
                m = HALL_REGEX.search(ht)
                if m:
                    hall = m.group(1).strip()
                    break

        if not booth:
            for b_el in card.css(".booth, .stand, .stall, [class*='booth'], [class*='stand'], [class*='stall']"):
                bt = _clean_text(b_el.get_all_text())
                m = BOOTH_REGEX.search(bt)
                if m:
                    booth = m.group(1).strip()
                    break

        # 3. Links (Website vs Detail URL)
        website: Optional[str] = None
        detail_url: Optional[str] = None

        for a_el in card.css("a[href]"):
            href = a_el.attrib.get("href", "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue

            full_url = urljoin(source_url, href)
            parsed = urlparse(full_url)
            link_host = parsed.netloc.lower()

            if link_host and base_host and link_host != base_host:
                if not website and not any(s in link_host for s in ["facebook", "twitter", "linkedin", "instagram", "youtube"]):
                    website = full_url
            else:
                if not detail_url:
                    detail_url = full_url

        # 4. Email & Phone
        email: Optional[str] = None
        emails: List[str] = []
        for mailto in card.css("a[href^='mailto:']"):
            href = mailto.attrib.get("href", "")
            raw_email = href.replace("mailto:", "").split("?")[0].strip()
            if EMAIL_REGEX.match(raw_email):
                emails.append(raw_email)
                if not email:
                    email = raw_email

        if not email:
            em = EMAIL_REGEX.search(card_text)
            if em:
                email = em.group(0)
                emails.append(email)

        phone: Optional[str] = None
        phones: List[str] = []
        for tel in card.css("a[href^='tel:']"):
            href = tel.attrib.get("href", "")
            raw_phone = href.replace("tel:", "").split("?")[0].strip()
            if raw_phone:
                phones.append(raw_phone)
                if not phone:
                    phone = raw_phone

        # 5. City, Country, Address
        city: Optional[str] = None
        country: Optional[str] = None
        for c_el in card.css(".city, [class*='city']"):
            city = _clean_text(c_el.get_all_text())
            break
        for co_el in card.css(".country, [class*='country']"):
            country = _clean_text(co_el.get_all_text())
            break

        rec_dict: Dict[str, Any] = {
            "company_name": company_name,
            "hall": hall,
            "booth": booth,
            "website": website,
            "detail_url": detail_url,
            "city": city,
            "country": country,
            "email": email,
            "emails": emails,
            "phone": phone,
            "phones": phones,
            "source_url": source_url,
            "confidence": 0.9,
        }
        raw_records.append(rec_dict)

    # ----------------------------------------------------------------------
    # Strategy 2: Directory Table Extraction
    # ----------------------------------------------------------------------
    if not raw_records:
        tables = selector.css("table")
        for tbl in tables:
            rows = tbl.css("tr")
            if len(rows) < 2:
                continue

            # Detect column header indices
            col_company_idx = None
            col_hall_idx = None
            col_booth_idx = None
            col_web_idx = None
            col_email_idx = None
            col_phone_idx = None

            header_cells = tbl.css("th")
            if not header_cells and rows:
                first_row_tds = rows[0].css("td")
                first_row_txt = " ".join(_clean_text(td.get_all_text()).lower() for td in first_row_tds)
                if any(k in first_row_txt for k in ["company", "exhibitor", "booth", "hall", "stall", "stand"]):
                    header_cells = first_row_tds

            if header_cells:
                for idx, cell in enumerate(header_cells):
                    h_text = _clean_text(cell.get_all_text()).lower()
                    if any(k in h_text for k in ["company", "exhibitor", "firm", "participant", "name"]) and not any(k in h_text for k in ["contact", "person"]):
                        if col_company_idx is None:
                            col_company_idx = idx
                    elif any(k in h_text for k in ["booth", "stall", "stand"]):
                        if col_booth_idx is None:
                            col_booth_idx = idx
                    elif any(k in h_text for k in ["hall", "pavilion", "hangar"]):
                        if col_hall_idx is None:
                            col_hall_idx = idx
                    elif any(k in h_text for k in ["website", "web", "url"]):
                        if col_web_idx is None:
                            col_web_idx = idx
                    elif "email" in h_text:
                        if col_email_idx is None:
                            col_email_idx = idx
                    elif any(k in h_text for k in ["phone", "tel", "mobile"]):
                        if col_phone_idx is None:
                            col_phone_idx = idx

            for row in rows:
                if row.css("th"):
                    continue
                cells = row.css("td")
                if not cells:
                    continue
                row_text = _clean_text(row.get_all_text())
                name_cand: Optional[str] = None
                name_cell = None

                if col_company_idx is not None and col_company_idx < len(cells):
                    cand = _clean_text(cells[col_company_idx].get_all_text())
                    if _is_valid_company_name(cand):
                        name_cand = cand
                        name_cell = cells[col_company_idx]

                if not name_cand:
                    for cell in cells:
                        cell_text = _clean_text(cell.get_all_text())
                        if _is_valid_company_name(cell_text):
                            name_cand = cell_text
                            name_cell = cell
                            break

                if name_cand:
                    hall_cand = None
                    booth_cand = None
                    detail_url = None
                    website = None
                    email = None
                    emails: List[str] = []
                    phone = None
                    phones: List[str] = []

                    if col_hall_idx is not None and col_hall_idx < len(cells):
                        raw_h = _clean_text(cells[col_hall_idx].get_all_text())
                        if raw_h and raw_h != "-":
                            hall_cand = re.sub(r"(?i)\bhall\b", "", raw_h).strip() or raw_h
                    if not hall_cand:
                        hm = HALL_REGEX.search(row_text)
                        if hm:
                            hall_cand = hm.group(1).strip()

                    if col_booth_idx is not None and col_booth_idx < len(cells):
                        raw_b = _clean_text(cells[col_booth_idx].get_all_text())
                        if raw_b and raw_b != "-":
                            booth_cand = re.sub(r"(?i)\b(?:booth|stand|stall)\b", "", raw_b).strip() or raw_b
                    if not booth_cand:
                        bm = BOOTH_REGEX.search(row_text)
                        if bm:
                            booth_cand = bm.group(1).strip()

                    # Extract links from company cell and row
                    candidate_anchors = []
                    if name_cell is not None:
                        for a in name_cell.css("a"):
                            candidate_anchors.append((a, True))
                    for a in row.css("a"):
                        candidate_anchors.append((a, False))

                    for a, is_name_anchor in candidate_anchors:
                        href = a.attrib.get("href", "").strip()
                        if not href or href.startswith(("#", "javascript:")):
                            continue
                        if href.startswith("mailto:"):
                            raw_email = href.replace("mailto:", "").split("?")[0].strip()
                            if EMAIL_REGEX.match(raw_email):
                                emails.append(raw_email)
                                if not email:
                                    email = raw_email
                            continue
                        if href.startswith("tel:"):
                            raw_phone = href.replace("tel:", "").split("?")[0].strip()
                            if raw_phone:
                                phones.append(raw_phone)
                                if not phone:
                                    phone = raw_phone
                            continue

                        full_u = urljoin(source_url, href)
                        parsed_u = urlparse(full_u)
                        link_h = parsed_u.netloc.lower()

                        if not link_h or link_h == base_host:
                            path_lower = parsed_u.path.lower()
                            is_detail = any(kw in path_lower for kw in DETAIL_PATH_KEYWORDS)
                            if (is_detail or is_name_anchor) and not detail_url:
                                detail_url = full_u
                        elif not website and _is_external_company_website(full_u, base_host):
                            website = full_u

                    if not email:
                        em = EMAIL_REGEX.search(row_text)
                        if em:
                            email = em.group(0)
                            emails.append(email)
                    if not phone:
                        pm = PHONE_REGEX.search(row_text)
                        if pm:
                            phone = pm.group(0)
                            phones.append(phone)

                    raw_records.append({
                        "company_name": name_cand,
                        "hall": hall_cand,
                        "booth": booth_cand,
                        "website": website,
                        "detail_url": detail_url,
                        "email": email,
                        "emails": emails,
                        "phone": phone,
                        "phones": phones,
                        "source_url": source_url,
                        "confidence": 0.85,
                    })

    # ----------------------------------------------------------------------
    # Strategy 3: Directory List Extraction (ul / ol)
    # ----------------------------------------------------------------------
    if not raw_records:
        list_items = selector.css("ul li, ol li")
        if len(list_items) >= 2:
            for li in list_items:
                li_text = _clean_text(li.get_all_text())
                # Check for link inside li
                a_tag = li.css("a")
                cand_name = None
                web = None
                detail_u = None
                if a_tag:
                    a_txt = _clean_text(a_tag[0].get_all_text())
                    if _is_valid_company_name(a_txt):
                        cand_name = a_txt
                    href = a_tag[0].attrib.get("href", "").strip()
                    if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                        full_u = urljoin(source_url, href)
                        parsed_u = urlparse(full_u)
                        link_h = parsed_u.netloc.lower()
                        if not link_h or link_h == base_host:
                            path_lower = parsed_u.path.lower()
                            is_detail = any(kw in path_lower for kw in DETAIL_PATH_KEYWORDS)
                            if is_detail or a_txt == cand_name:
                                detail_u = full_u
                        elif _is_external_company_website(full_u, base_host):
                            web = full_u

                if not cand_name and _is_valid_company_name(li_text):
                    cand_name = li_text

                if cand_name:
                    raw_records.append({
                        "company_name": cand_name,
                        "website": web,
                        "detail_url": detail_u,
                        "source_url": source_url,
                        "confidence": 0.8,
                    })

    return raw_records


class ScraplingExtractorAdapter(BaseHTMLExtractorAdapter):
    """
    Adapter implementing in-memory Scrapling DOM extraction isolated inside ParserWorkerPool
    with automatic quality evaluation and deterministic fallback to legacy BeautifulSoup.
    """

    def __init__(
        self,
        worker_pool: Optional[ParserWorkerPool] = None,
        timeout: Optional[float] = None,
        enable_fallback: bool = True,
    ) -> None:
        self._pool = worker_pool or ParserWorkerPool()
        self._timeout = timeout
        self._enable_fallback = enable_fallback
        self.last_telemetry: Optional[Dict[str, Any]] = None

    @property
    def backend_name(self) -> str:
        return "scrapling"

    @property
    def worker_pool(self) -> ParserWorkerPool:
        return self._pool

    @property
    def enable_fallback(self) -> bool:
        return self._enable_fallback

    def extract(self, html: str, source_url: str) -> List[ExhibitorRecord]:
        """
        Execute Scrapling in-memory DOM extraction with automatic quality evaluation
        and fallback to legacy BeautifulSoup when quality criteria are not met.
        """
        import time
        from app.extraction.adapters.quality import evaluate_scrapling_quality

        start_t = time.perf_counter()

        if not html or not html.strip():
            self.last_telemetry = {
                "selected_backend": "scrapling",
                "scrapling_records_count": 0,
                "quality_score": 1.0,
                "fallback_triggered": False,
                "fallback_reason": "empty_html",
                "legacy_records_count": 0,
                "total_duration_ms": (time.perf_counter() - start_t) * 1000.0,
            }
            return []

        # 1. Execute Scrapling DOM parse inside isolated worker pool
        result = self._pool.execute_parse(
            html=html,
            source_url=source_url,
            timeout=self._timeout,
        )

        scrapling_records = result.records if result.status == "SUCCESS" else []
        scrape_error = result.error_message if result.status != "SUCCESS" else None

        # 2. Evaluate Scrapling Extraction Quality
        quality = evaluate_scrapling_quality(
            records=scrapling_records,
            html=html,
            source_url=source_url,
            scrape_error=scrape_error,
        )

        # 3. Assess Fallback Requirement
        if not quality.fallback_recommended or not self._enable_fallback:
            total_duration_ms = (time.perf_counter() - start_t) * 1000.0
            self.last_telemetry = {
                "selected_backend": "scrapling",
                "scrapling_records_count": len(scrapling_records),
                "quality_score": quality.quality_score,
                "quality_evaluation": quality.model_dump(),
                "fallback_triggered": False,
                "fallback_reason": None,
                "legacy_records_count": 0,
                "total_duration_ms": total_duration_ms,
            }
            return scrapling_records

        # 4. Deterministic Fallback to Legacy BeautifulSoup
        logger.info(
            "Scrapling fallback triggered (reason: %s); executing legacy BS4 extractor",
            quality.fallback_reason,
        )
        from app.extraction.html_records import _extract_html_records_internal

        legacy_records = _extract_html_records_internal(html=html, source_url=source_url)
        total_duration_ms = (time.perf_counter() - start_t) * 1000.0

        self.last_telemetry = {
            "selected_backend": "legacy",
            "scrapling_records_count": len(scrapling_records),
            "quality_score": quality.quality_score,
            "quality_evaluation": quality.model_dump(),
            "fallback_triggered": True,
            "fallback_reason": quality.fallback_reason,
            "legacy_records_count": len(legacy_records),
            "total_duration_ms": total_duration_ms,
        }
        return legacy_records
