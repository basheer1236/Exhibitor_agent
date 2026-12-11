"""
Deterministic Access & Exhibitor Directory Page Verifier (Phase 1).

Separates:
1. Access verification (HTTP 401/403/429 and HTTP 200 CAPTCHA/bot challenge detection)
2. Page-level exhibitor directory verification (VALID_EXHIBITOR_DIRECTORY,
   NON_DIRECTORY_PAGE, EMPTY_DIRECTORY, REQUIRES_REVIEW)

Zero LLM or external AI dependencies.
"""

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.core.diagnostics import FailureCategory


class AccessStatus(str, Enum):
    ACCESSIBLE = "ACCESSIBLE"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    ACCESS_FORBIDDEN = "ACCESS_FORBIDDEN"
    RATE_LIMITED = "RATE_LIMITED"
    CAPTCHA_CHALLENGE = "CAPTCHA_CHALLENGE"


@dataclass
class AccessVerificationResult:
    status: AccessStatus
    status_code: Optional[int] = None
    is_accessible: bool = True
    failure_category: Optional[FailureCategory] = None
    retry_eligible: bool = False
    user_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "status_code": self.status_code,
            "is_accessible": self.is_accessible,
            "failure_category": self.failure_category.value if self.failure_category else None,
            "retry_eligible": self.retry_eligible,
            "user_message": self.user_message,
        }


class PageVerificationStatus(str, Enum):
    VALID_EXHIBITOR_DIRECTORY = "VALID_EXHIBITOR_DIRECTORY"
    NON_DIRECTORY_PAGE = "NON_DIRECTORY_PAGE"
    EMPTY_DIRECTORY = "EMPTY_DIRECTORY"
    REQUIRES_REVIEW = "REQUIRES_REVIEW"


@dataclass
class PageVerificationResult:
    status: PageVerificationStatus
    pos_score: int = 0
    neg_score: int = 0
    has_corroborated_structure: bool = False
    has_dynamic_directory_evidence: bool = False
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "pos_score": self.pos_score,
            "neg_score": self.neg_score,
            "has_corroborated_structure": self.has_corroborated_structure,
            "has_dynamic_directory_evidence": self.has_dynamic_directory_evidence,
            "reasons": self.reasons,
        }


_CAPTCHA_MARKERS = (
    "cf-turnstile",
    "challenges.cloudflare.com",
    "attention required! | cloudflare",
    "just a moment...",
    "checking your browser before accessing",
    "g-recaptcha",
    "hcaptcha",
    "verify you are human",
    "are you a robot",
    "bot detection",
    "px-captcha",
)

_EXHIBITOR_API_KEYWORDS = (
    "exhibitor", "exhib", "getexhib", "company", "companies", "vendor",
    "directory", "participant", "stand", "booth", "stall", "catalog", "catalogue",
    "graphql", "search-companies", "datatable",
)

_UNRELATED_API_KEYWORDS = (
    "analytics", "tracking", "telemetry", "wp-json/wp/v2/", "oembed",
    "registration", "/auth/", "/upload", "/debug-log/", "countries",
    "cities", "states", "maps", "google-analytics", "googletagmanager",
)

_EXHIBITOR_IFRAME_KEYWORDS = (
    "exhibitor", "directory", "booth", "stand", "stall", "floorplan",
    "floor-plan", "swapcard", "expofp", "mapyourshow", "a2z", "participant",
    "company", "vendor", "catalog", "catalogue", "pre-fair",
)

_UNRELATED_IFRAME_KEYWORDS = (
    "youtube", "vimeo", "maps.google", "google.com/maps", "openstreetmap",
    "analytics", "doubleclick", "googletagmanager", "facebook", "instagram",
    "twitter", "linkedin", "recaptcha", "hcaptcha", "registration", "signup",
    "form", "typeform", "hubspot", "calendly",
)

_EXHIBITOR_HEADING_PATTERNS = (
    "exhibitor", "exhibitors", "exhibiting companies", "exhibitor list",
    "exhibitors list", "exhibitor directory", "booth list", "floor plan",
)

_GENERIC_DIRECTORY_TERMS = (
    "participants", "companies", "directory", "brands", "vendors", "suppliers",
)

_NON_DIRECTORY_HEADINGS_OR_PATHS = (
    "sponsors", "our sponsors", "sponsorship", "partners", "our partners",
    "media partners", "speakers", "keynote speakers", "agenda", "schedule",
    "conference program", "press release", "news", "blog", "login",
    "register", "visitor registration", "exhibitor manual", "why exhibit",
    "become an exhibitor", "about us", "contact us",
)


def classify_http_status_error(status_code: Optional[int], exc_message: str = "") -> Optional[AccessVerificationResult]:
    """Classifies HTTP 401, 403, and 429 status errors into structured AccessVerificationResult."""
    if status_code == 401:
        return AccessVerificationResult(
            status=AccessStatus.AUTH_REQUIRED,
            status_code=401,
            is_accessible=False,
            failure_category=FailureCategory.ACCESS_RESTRICTED,
            retry_eligible=False,
            user_message="Access restricted: Website requires authentication (HTTP 401).",
        )
    if status_code == 403:
        return AccessVerificationResult(
            status=AccessStatus.ACCESS_FORBIDDEN,
            status_code=403,
            is_accessible=False,
            failure_category=FailureCategory.ACCESS_RESTRICTED,
            retry_eligible=False,
            user_message="Access restricted: Website blocked automated access (HTTP 403).",
        )
    if status_code == 429:
        return AccessVerificationResult(
            status=AccessStatus.RATE_LIMITED,
            status_code=429,
            is_accessible=False,
            failure_category=FailureCategory.ACCESS_RESTRICTED,
            retry_eligible=True,
            user_message="Rate limited by website (HTTP 429); please retry later.",
        )
    return None


def verify_page_access(
    status_code: Optional[int] = 200,
    html: str = "",
    url: str = "",
) -> AccessVerificationResult:
    """Inspects an HTTP response for access restrictions or CAPTCHA/bot challenges."""
    if status_code in {401, 403, 429}:
        res = classify_http_status_error(status_code)
        if res:
            return res

    html_lower = (html or "").lower()
    if html_lower:
        soup = BeautifulSoup(html, "html.parser")
        body_text = soup.get_text(" ", strip=True)
        # Check for CAPTCHA / bot challenge interstitials (avoid false positives on pages with real content)
        has_marker = any(marker in html_lower for marker in _CAPTCHA_MARKERS)
        if has_marker and len(body_text) < 2500:
            return AccessVerificationResult(
                status=AccessStatus.CAPTCHA_CHALLENGE,
                status_code=status_code,
                is_accessible=False,
                failure_category=FailureCategory.ACCESS_RESTRICTED,
                retry_eligible=False,
                user_message="Automated access challenge (CAPTCHA / bot verification) detected on page.",
            )

    return AccessVerificationResult(
        status=AccessStatus.ACCESSIBLE,
        status_code=status_code,
        is_accessible=True,
        failure_category=None,
        retry_eligible=False,
        user_message="Website is accessible.",
    )


def _is_exhibitor_api_url(api_url: str) -> bool:
    u = (api_url or "").lower()
    if any(unrel in u for unrel in _UNRELATED_API_KEYWORDS):
        return False
    return any(kw in u for kw in _EXHIBITOR_API_KEYWORDS)


def _has_exhibitor_iframe(soup: BeautifulSoup) -> bool:
    for ifr in soup.find_all("iframe", src=True):
        if ifr.find_parent("noscript"):
            continue
        src = (ifr.get("src") or "").lower()
        if any(unrel in src for unrel in _UNRELATED_IFRAME_KEYWORDS):
            continue
        title = (ifr.get("title") or "").lower()
        ifr_id = (ifr.get("id") or "").lower()
        ifr_cls = " ".join(ifr.get("class", [])).lower()
        parent_text = (ifr.parent.get_text(" ", strip=True)[:200].lower() if ifr.parent else "")
        combined = f"{src} {title} {ifr_id} {ifr_cls} {parent_text}"
        if any(kw in combined for kw in _EXHIBITOR_IFRAME_KEYWORDS):
            return True
    return False


def verify_directory_page(
    html: str,
    url: str,
    title: str = "",
    headings: Optional[List[str]] = None,
    meta_description: str = "",
    api_candidates: Optional[List[str]] = None,
    detail_links: Optional[List[str]] = None,
) -> PageVerificationResult:
    """
    Deterministic page-level verification of an accessible URL.
    Decision precedence:
      1. NON_DIRECTORY_PAGE (strong non-directory evidence and no corroborated exhibitor structure)
      2. EMPTY_DIRECTORY (directory intent + no corroborated structure + no exhibitor dynamic evidence)
      3. VALID_EXHIBITOR_DIRECTORY
      4. REQUIRES_REVIEW (ambiguous pages proceed to existing extraction)
    """
    soup = BeautifulSoup(html or "", "html.parser")
    headings = headings if headings is not None else [
        h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2", "h3"]) if h.get_text(" ", strip=True)
    ]
    if not title:
        t_tag = soup.find("title")
        title = t_tag.get_text(" ", strip=True) if t_tag else ""

    parsed_url = urlparse(url or "")
    url_path = (parsed_url.path or "").lower()
    title_lower = title.lower()
    primary_headings_lower = " ".join(headings[:3]).lower()
    header_context = f"{url_path} {title_lower} {primary_headings_lower}"
    body_text = soup.get_text(" ", strip=True)
    body_lower = body_text[:6000].lower()

    reasons: List[str] = []
    pos_score = 0
    neg_score = 0

    # ------------------------------------------------------------------
    # 1. Corroborated exhibitor structural signals
    # ------------------------------------------------------------------
    populated_table_rows = 0
    has_booth_table_header = False
    for tbl in soup.find_all("table"):
        ths = [th.get_text(" ", strip=True).lower() for th in tbl.find_all("th")]
        if any(k in th_txt for th_txt in ths for k in ("booth", "stand", "stall", "hall")):
            has_booth_table_header = True
        for tr in tbl.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if any(len(cell) >= 2 for cell in tds):
                populated_table_rows += 1

    # Count populated company cards (text + link/booth, NOT bare image-logo grids)
    populated_cards = 0
    card_selectors = ".exhibitor-card, .exhibitor-item, .ex-card, .company-card, .directory-item, article"
    for card in soup.select(card_selectors):
        if card.find_parent(["header", "nav", "footer"]):
            continue
        card_cls = " ".join(card.get("class", [])).lower()
        if "sponsor" in card_cls and not re.search(r"\b(?:booth|stand|stall)\b", card.get_text(" ", strip=True).lower()):
            continue
        card_txt = card.get_text(" ", strip=True)
        has_link = bool(card.find("a", href=True))
        if len(card_txt) >= 3 and (has_link or re.search(r"\b(?:booth|stand|stall|hall)\b", card_txt, re.I)):
            populated_cards += 1

    booth_mentions = len(re.findall(r"\b(?:booth|stand|stall)\s*(?:no\.?|number|#|:)?\s*[A-Za-z0-9\-]+", body_lower))

    relevant_apis = [u for u in (api_candidates or []) if _is_exhibitor_api_url(u)]
    valid_detail_links = [u for u in (detail_links or []) if "sponsor" not in u.lower() and "speaker" not in u.lower()]

    has_corroborated_structure = (
        populated_table_rows >= 3
        or populated_cards >= 3
        or booth_mentions >= 2
        or len(relevant_apis) > 0
        or len(valid_detail_links) >= 2
    )

    # ------------------------------------------------------------------
    # 2. Exhibitor-associated dynamic directory evidence (Safeguarded)
    # ------------------------------------------------------------------
    has_exhibitor_iframe = _has_exhibitor_iframe(soup)
    has_exhibitor_script_data = False
    for s in soup.find_all("script"):
        s_txt = (s.string or "").lower()
        if not s_txt:
            continue
        # Exclude generic registration, analytics, tracking, and upload scripts
        if any(ign in s_txt for ign in ("googletagmanager", "google-analytics", "gtag(", "fbq(", "registrationapi", "indiasoft-registration")) and not any(
            dir_sig in s_txt for dir_sig in ("exhibitor-list-table", "getexhib", "exhibitorsdata")
        ):
            continue
        # 1. Exhibitor/company directory context (not triggered by 'exhibitor' alone)
        has_context = any(
            k in s_txt
            for k in ("exhibitor", "getexhib", "exhibitorsdata", "exhibitor-list-table", "company_name", "stand_number", "booth", "stall")
        )
        if not has_context:
            continue
        # 2. Meaningful dynamic data-loading or structured-data signal (never 'exhibitor' itself)
        has_data_signal = (
            any(sig in s_txt for sig in ("datatable", "$.ajax", "ajax:", "fetch(", "axios.", "xmlhttprequest", "window.__next_data__", "window.__nuxt__"))
            or bool(re.search(r"\[\s*\{", s_txt))
        )
        if has_data_signal:
            has_exhibitor_script_data = True
            break

    has_dynamic_directory_evidence = (
        len(relevant_apis) > 0
        or has_exhibitor_iframe
        or has_exhibitor_script_data
    )

    # ------------------------------------------------------------------
    # 3. Positive & Negative Scoring
    # ------------------------------------------------------------------
    has_exhibitor_heading = any(kw in header_context for kw in _EXHIBITOR_HEADING_PATTERNS)
    has_generic_heading = any(kw in header_context for kw in _GENERIC_DIRECTORY_TERMS)

    if has_exhibitor_heading:
        pos_score += 35
        reasons.append("Exhibitor keyword found in URL, title, or heading")
    elif has_generic_heading:
        pos_score += 5
        reasons.append("Generic directory term found in URL, title, or heading")

    if has_booth_table_header or booth_mentions >= 2:
        pos_score += 30
        reasons.append("Booth/stand/hall structural signals detected")

    if populated_table_rows >= 3 or populated_cards >= 3:
        pos_score += 20
        reasons.append("Populated directory table rows or company cards detected")

    if len(relevant_apis) > 0 or len(valid_detail_links) >= 2:
        pos_score += 15
        reasons.append("Exhibitor-associated API endpoint or detail links detected")

    # Negative non-directory signals
    matched_neg_headers = [kw for kw in _NON_DIRECTORY_HEADINGS_OR_PATHS if re.search(rf"\b{re.escape(kw)}\b", header_context)]
    if matched_neg_headers:
        neg_score += 45
        reasons.append(f"Non-directory header/path signal: {matched_neg_headers[0]}")

    if any(p in body_lower for p in ("platinum sponsor", "gold sponsor", "silver sponsor", "media partner", "keynote speaker", "session schedule")):
        if not has_corroborated_structure:
            neg_score += 30
            reasons.append("Sponsor/speaker/agenda body signals without corroborated exhibitor structure")

    # Mixed-page protection: cap negative score ONLY when concrete exhibitor structure is corroborated
    if has_corroborated_structure:
        neg_score = min(neg_score, 20)

    has_directory_intent = has_exhibitor_heading or has_booth_table_header

    # ------------------------------------------------------------------
    # 4. Exact Precedence Decision Order
    # ------------------------------------------------------------------
    # 1) Strong NON_DIRECTORY_PAGE evidence without corroborated exhibitor structure
    if neg_score >= 45 and not has_corroborated_structure:
        return PageVerificationResult(
            status=PageVerificationStatus.NON_DIRECTORY_PAGE,
            pos_score=pos_score,
            neg_score=neg_score,
            has_corroborated_structure=has_corroborated_structure,
            has_dynamic_directory_evidence=has_dynamic_directory_evidence,
            reasons=reasons,
        )

    # 2) Confirmed EMPTY_DIRECTORY
    if has_directory_intent and not has_corroborated_structure and not has_dynamic_directory_evidence:
        return PageVerificationResult(
            status=PageVerificationStatus.EMPTY_DIRECTORY,
            pos_score=pos_score,
            neg_score=neg_score,
            has_corroborated_structure=has_corroborated_structure,
            has_dynamic_directory_evidence=has_dynamic_directory_evidence,
            reasons=reasons + ["Intended exhibitor directory contains no populated records or dynamic directory evidence"],
        )

    # 3) VALID_EXHIBITOR_DIRECTORY
    if (pos_score >= 45 and (has_corroborated_structure or has_dynamic_directory_evidence)) or (
        has_directory_intent and has_dynamic_directory_evidence
    ):
        return PageVerificationResult(
            status=PageVerificationStatus.VALID_EXHIBITOR_DIRECTORY,
            pos_score=pos_score,
            neg_score=neg_score,
            has_corroborated_structure=has_corroborated_structure,
            has_dynamic_directory_evidence=has_dynamic_directory_evidence,
            reasons=reasons,
        )

    # 4) Ambiguous fallback -> REQUIRES_REVIEW (proceeds to extraction)
    return PageVerificationResult(
        status=PageVerificationStatus.REQUIRES_REVIEW,
        pos_score=pos_score,
        neg_score=neg_score,
        has_corroborated_structure=has_corroborated_structure,
        has_dynamic_directory_evidence=has_dynamic_directory_evidence,
        reasons=reasons + ["Ambiguous page structure; proceeding to controlled extraction"],
    )
