"""
DOM container matching and link association engine.
Implements the Smallest Self-Contained Structural Container Principle,
closed 6-category link classification, and conservative three-state website verification.
"""

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from app.core.contracts import EvidenceTier
from app.extraction.html_records import _is_inside_global_layout, _is_valid_company_name
from app.extraction.normalizer import normalize_company_name
from app.guardrails.url import is_hostname_obviously_internal, validate_url


class LinkCategory(str, Enum):
    """Mutually exclusive 6-category taxonomy for link classification."""
    INTERACTIVE_OR_UNSUPPORTED = "INTERACTIVE_OR_UNSUPPORTED"
    DOCUMENT_OR_MEDIA = "DOCUMENT_OR_MEDIA"
    TRACKING_OR_SOCIAL = "TRACKING_OR_SOCIAL"
    EXTERNAL_COMPANY_WEBSITE = "EXTERNAL_COMPANY_WEBSITE"
    DIRECTORY_NAVIGATION = "DIRECTORY_NAVIGATION"
    INTERNAL_DIRECTORY_PROFILE = "INTERNAL_DIRECTORY_PROFILE"


class WebsiteState(str, Enum):
    """Three-state conservative website representation."""
    UNAVAILABLE = "UNAVAILABLE"
    DISCOVERED_URL = "DISCOVERED_URL"
    SYNTACTICALLY_VALID_URL = "SYNTACTICALLY_VALID_URL"
    VERIFIED_OFFICIAL_WEBSITE = "VERIFIED_OFFICIAL_WEBSITE"


@dataclass
class WebsiteEvidence:
    url: Optional[str] = None
    state: WebsiteState = WebsiteState.UNAVAILABLE
    evidence_detail: str = ""
    is_verified: bool = False


@dataclass
class DOMCardAssociation:
    company_name: str
    detail_url: Optional[str] = None
    website_url: Optional[str] = None
    website_evidence: WebsiteEvidence = field(default_factory=WebsiteEvidence)
    evidence_snippet: str = ""
    evidence_tier: EvidenceTier = EvidenceTier.TIER_3_CONTAINER_DOM
    is_ambiguous: bool = False


# Known ad/redirect tracking networks
TRACKING_DOMAINS = {
    "doubleclick.net", "googleadservices.com", "bit.ly", "tinyurl.com",
    "t.co", "clickserve.dartsearch.net", "adservice.google.com",
    "links.iterable.com", "trk.klaviyo.com", "outbrain.com", "taboola.com",
}

# Known social platform root domains (and subdomains)
SOCIAL_DOMAINS = {
    "linkedin.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "pinterest.com", "tiktok.com",
}

# Common file extensions for documents or media assets
DOCUMENT_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".tar", ".gz",
    ".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".mp4", ".mov",
}

# Known internal site-wide navigation path segments
SITE_NAVIGATION_PATHS = {
    "search", "login", "signin", "register", "signup", "cart",
    "floorplan", "floor-plan", "map", "interactive-map", "schedule",
    "agenda", "speakers", "contact", "contact-us", "privacy",
    "privacy-policy", "terms", "terms-of-use", "cookie-policy",
    "about", "about-us", "faq", "faqs", "help", "tickets", "pricing",
}

# Directory profile tokens in URL paths
PROFILE_PATH_TOKENS = {
    "/exhibitor/", "/exhibitors/", "/company/", "/companies/",
    "/profile/", "/profiles/", "/stand/", "/stands/", "/booth/",
    "/booths/", "/detail/", "/details/", "/co/", "/catalog/", "/catalogue/",
    "/showcompanydetails", "/exhibitordetails",
}

# Profile action phrases
PROFILE_ACTION_PHRASES = {
    "view profile", "company profile", "exhibitor profile", "details",
    "more info", "more information", "stand details", "booth details",
    "view details", "visit booth", "visit stand", "view booth", "learn more",
}


class ContainerMatcher:
    """
    Generic, deterministic DOM association engine.
    Locates repeating structural cards or single-card fallbacks,
    classifies links using the 6-category taxonomy, and associates company names
    with profile URLs and external websites while preserving ambiguity.
    """

    def __init__(self, base_url: str):
        self.base_url = base_url
        parsed = urlparse(base_url)
        self.base_scheme = (parsed.scheme or "http").lower()
        self.base_host = (parsed.netloc or "").lower()

    def classify_link(self, href: str, text: str = "") -> LinkCategory:
        """
        Classify candidate link into one of six mutually exclusive categories.
        Order of evaluation is strictly enforced.
        """
        if not href:
            return LinkCategory.INTERACTIVE_OR_UNSUPPORTED

        clean_href = href.strip()
        lower_href = clean_href.lower()

        # Category 1: Interactive or unsupported destinations
        if any(lower_href.startswith(proto) for proto in [
            "javascript:", "mailto:", "tel:", "#", "data:", "whatsapp:", "sms:",
        ]):
            return LinkCategory.INTERACTIVE_OR_UNSUPPORTED

        # Resolve URL relative to base_url
        try:
            full_url = urljoin(self.base_url, clean_href)
            parsed = urlparse(full_url)
        except Exception:
            return LinkCategory.INTERACTIVE_OR_UNSUPPORTED

        parsed_path = (parsed.path or "").lower()
        parsed_netloc = (parsed.netloc or "").lower()

        # Category 2: Document or media downloads
        if any(parsed_path.endswith(ext) for ext in DOCUMENT_EXTENSIONS):
            return LinkCategory.DOCUMENT_OR_MEDIA

        # Host evaluation
        is_external = bool(parsed_netloc and self.base_host and parsed_netloc != self.base_host)

        if is_external:
            # Category 3: Tracking or social (including subdomains)
            if any(parsed_netloc == d or parsed_netloc.endswith("." + d) for d in TRACKING_DOMAINS):
                return LinkCategory.TRACKING_OR_SOCIAL
            if any(parsed_netloc == d or parsed_netloc.endswith("." + d) for d in SOCIAL_DOMAINS):
                return LinkCategory.TRACKING_OR_SOCIAL

            # Category 4: External company website candidate
            return LinkCategory.EXTERNAL_COMPANY_WEBSITE

        # Internal/same-host links
        # Category 5: Directory navigation check
        path_parts = [p for p in parsed_path.strip("/").split("/") if p]
        first_segment = path_parts[0] if path_parts else ""

        if first_segment in SITE_NAVIGATION_PATHS:
            return LinkCategory.DIRECTORY_NAVIGATION

        query = (parsed.query or "").lower()
        if any(qp in query for qp in ["page=", "p=", "sort=", "order=", "view=grid", "view=list", "filter="]):
            if not any(sig in lower_href for sig in ["exhibitor", "company", "stand", "booth", "detail"]):
                return LinkCategory.DIRECTORY_NAVIGATION

        # Category 6: Internal directory profile candidate
        is_profile_path = any(tok in parsed_path for tok in PROFILE_PATH_TOKENS)
        clean_text = " ".join(text.strip().lower().split())
        is_profile_action = clean_text in PROFILE_ACTION_PHRASES or any(p in clean_text for p in [
            "view profile", "stand details", "booth details", "company profile",
        ])

        if is_profile_path or is_profile_action:
            return LinkCategory.INTERNAL_DIRECTORY_PROFILE

        # Conservative internal default: treat unconfirmed internal links as navigation
        return LinkCategory.DIRECTORY_NAVIGATION

    def evaluate_website_evidence(self, anchor: Tag, full_url: str) -> WebsiteEvidence:
        """
        Evaluate external website candidates through the conservative three-state model:
        DISCOVERED_URL -> SYNTACTICALLY_VALID_URL -> VERIFIED_OFFICIAL_WEBSITE.
        """
        evidence = WebsiteEvidence(
            url=full_url,
            state=WebsiteState.DISCOVERED_URL,
            evidence_detail="Extracted external anchor href from card DOM",
            is_verified=False,
        )

        # State 2: Syntactically Valid URL & Safe Check
        try:
            parsed = urlparse(full_url)
            if parsed.scheme.lower() not in {"http", "https"}:
                return evidence
            host = parsed.netloc.lower()
            if not host or "." not in host or host.startswith((".", "-")):
                return evidence
            # Basic security verification: not internal host, passes validate_url
            if is_hostname_obviously_internal(host):
                return evidence
            validate_url(full_url)

            evidence.state = WebsiteState.SYNTACTICALLY_VALID_URL
            evidence.evidence_detail = "Valid public HTTP(S) FQDN passing security gateway validation"
        except Exception:
            return evidence

        # State 3: Authoritative Verification Ladder
        rel_tokens = set(str(anchor.get("rel", "")).lower().split())
        has_official_rel = "official" in rel_tokens

        anchor_text = anchor.get_text(" ", strip=True).lower()
        has_official_label = any(lbl in anchor_text for lbl in [
            "official website", "official site", "company website", "official homepage",
        ])

        # Microdata or schema.org check on parent / container
        has_schema = False
        itemprop = anchor.get("itemprop", "").lower()
        if itemprop in {"url", "sameas"}:
            parent_scope = anchor.find_parent(attrs={"itemscope": True})
            if parent_scope and any(t in parent_scope.get("itemtype", "").lower() for t in ["organization", "corporation", "exhibitor"]):
                has_schema = True

        if has_official_rel or has_official_label or has_schema:
            evidence.state = WebsiteState.VERIFIED_OFFICIAL_WEBSITE
            evidence.is_verified = True
            evidence.evidence_detail = "Authoritative verification: rel=official, official label, or Schema.org"

        return evidence

    def extract_associations(self, html: str) -> list[DOMCardAssociation]:
        """
        Perform O(N) single-pass structural DOM partitioning and extract
        card associations with field provenance and ambiguity preservation.
        """
        if not html or not isinstance(html, str):
            return []

        soup = BeautifulSoup(html, "html.parser")
        containers = self._find_candidate_containers(soup)
        associations: list[DOMCardAssociation] = []

        for container in containers:
            assoc = self._process_container(container)
            if assoc:
                associations.append(assoc)

        return associations

    def _is_atomic_card(self, container: Tag) -> bool:
        """Check if container is an atomic card rather than a section/department wrapper."""
        valid_headings = 0
        for h in container.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
            text = h.get_text(" ", strip=True)
            if _is_valid_company_name(text):
                valid_headings += 1
                if valid_headings > 1:
                    return False
        return True

    def _find_candidate_containers(self, soup: BeautifulSoup) -> list[Tag]:
        """
        Detect candidate card containers using Smallest Repeating Sibling Principle,
        with single-card directory fallback.
        Prunes ancestor-descendant overlap to guarantee disjoint subtrees.
        """
        candidate_containers: list[Tag] = []

        # Tier 1: Sibling and structural clustering
        parent_map: dict[int, list[Tag]] = {}
        sig_map: dict[str, list[Tag]] = {}

        for el in soup.find_all(["div", "article", "section", "li", "tr"]):
            if _is_inside_global_layout(el):
                continue
            # Skip outer monolithic containers
            if len(el.get_text(strip=True)) > 4000:
                continue

            # Group by parent
            parent = el.parent
            if parent:
                parent_map.setdefault(id(parent), []).append(el)

            # Also group globally by tag + class signature
            classes = " ".join(sorted(el.get("class", [])))
            if classes:
                sig = f"{el.name}.{classes}"
                sig_map.setdefault(sig, []).append(el)

        best_clusters: list[list[Tag]] = []

        # Collect from parent map
        for p_id, children in parent_map.items():
            if len(children) < 2:
                continue
            sig_groups: dict[str, list[Tag]] = {}
            for ch in children:
                tag_name = ch.name
                classes = " ".join(sorted(ch.get("class", [])))
                sig = f"{tag_name}.{classes}" if classes else tag_name
                sig_groups.setdefault(sig, []).append(ch)

            for sig, group in sig_groups.items():
                if len(group) >= 2:
                    valid_group = [g for g in group if len(g.get_text(strip=True)) >= 3]
                    if len(valid_group) >= 2:
                        best_clusters.append(valid_group)

        # Collect from global signature map
        for sig, group in sig_map.items():
            if len(group) >= 2:
                valid_group = [g for g in group if len(g.get_text(strip=True)) >= 3]
                if len(valid_group) >= 2:
                    best_clusters.append(valid_group)

        if best_clusters:
            # Score clusters: reject non-atomic section wrappers, prefer atomic cards with distinct names
            scored_clusters = []
            for cluster in best_clusters:
                # Filter out section wrappers containing >1 valid company headings
                if any(not self._is_atomic_card(item) for item in cluster[:5]):
                    continue

                valid_name_count = 0
                for item in cluster[:15]:
                    if self._extract_identity(item):
                        valid_name_count += 1

                if valid_name_count >= 1:
                    scored_clusters.append((valid_name_count, len(cluster), cluster))

            scored_clusters.sort(key=lambda x: (x[0] >= 2, x[1], x[0]), reverse=True)
            if scored_clusters:
                candidate_containers = scored_clusters[0][2]

        # Tier 2: Single-Card Directory Fallback
        if not candidate_containers:
            # Check standalone article
            articles = soup.find_all("article")
            if len(articles) == 1 and not _is_inside_global_layout(articles[0]):
                if self._extract_identity(articles[0]):
                    candidate_containers = [articles[0]]

            # Check single tr inside tbody
            if not candidate_containers:
                tbodies = soup.find_all("tbody")
                for tb in tbodies:
                    rows = [r for r in tb.find_all("tr", recursive=False) if not r.find_all("th")]
                    if len(rows) == 1 and not _is_inside_global_layout(rows[0]):
                        if self._extract_identity(rows[0]):
                            candidate_containers = [rows[0]]
                            break

            # Check single li inside list
            if not candidate_containers:
                for lst in soup.find_all(["ul", "ol"]):
                    items = lst.find_all("li", recursive=False)
                    if len(items) == 1 and not _is_inside_global_layout(items[0]):
                        if self._extract_identity(items[0]):
                            candidate_containers = [items[0]]
                            break

            # Check single card element with explicit card class
            if not candidate_containers:
                for el in soup.find_all("div"):
                    if _is_inside_global_layout(el) or len(el.get_text(strip=True)) > 4000:
                        continue
                    cls = " ".join(el.get("class", [])).lower()
                    if any(k in cls for k in ["exhibitor-card", "company-card", "directory-item", "stand-card"]):
                        if self._extract_identity(el):
                            candidate_containers = [el]
                            break

        # Prune ancestor-descendant overlap: keep leaf/smallest structural containers
        container_ids = {id(c) for c in candidate_containers}
        leaf_containers = [
            c for c in candidate_containers
            if not any(id(child) in container_ids for child in c.find_all(True))
        ]
        return leaf_containers or candidate_containers

    def _extract_identity(self, container: Tag) -> Optional[str]:
        """
        Extract company identity string from within container.
        Validates via _is_valid_company_name.
        """
        # Priority 1: Headings h1-h6
        for h in container.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
            h_text = h.get_text(" ", strip=True)
            if _is_valid_company_name(h_text):
                return normalize_company_name(h_text)

        # Priority 2: Semantic name/title classes
        for el in container.find_all(True):
            if el.name in ["script", "style", "table", "tbody", "tr", "button"]:
                continue
            cls = (" ".join(el.get("class", [])) + " " + el.get("id", "")).lower()
            if any(k in cls for k in ["name", "title", "company", "exhibitor"]):
                if any(ign in cls for ign in ["btn", "button", "badge", "icon", "tag", "category"]):
                    continue
                el_text = el.get_text(" ", strip=True)
                if _is_valid_company_name(el_text):
                    return normalize_company_name(el_text)

        # Priority 3: Bold / Strong elements
        for el in container.find_all(["strong", "b"]):
            b_text = el.get_text(" ", strip=True)
            if _is_valid_company_name(b_text):
                return normalize_company_name(b_text)

        # Priority 4: Image alt text
        for img in container.find_all("img", alt=True):
            alt_text = img["alt"].strip()
            if _is_valid_company_name(alt_text) and alt_text.lower() not in {
                "logo", "image", "photo", "banner", "sponsor", "icon", "avatar",
            }:
                return normalize_company_name(alt_text)

        # Priority 5: Table cell text (for tr container)
        if container.name == "tr":
            for td in container.find_all("td"):
                td_text = td.get_text(" ", strip=True)
                if _is_valid_company_name(td_text):
                    return normalize_company_name(td_text)

        return None

    def _process_container(self, container: Tag) -> Optional[DOMCardAssociation]:
        """Process an atomic container, score links, and extract association."""
        company_name = self._extract_identity(container)
        if not company_name or not _is_valid_company_name(company_name):
            return None

        # Build raw snippet truncated to <= 200 characters
        raw_html = str(container).strip()
        raw_snippet = raw_html[:197] + "..." if len(raw_html) > 200 else raw_html

        # Identity element reference for proximity calculation
        identity_tag = None
        for cand in container.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "img"]):
            if company_name.lower() in cand.get_text(" ", strip=True).lower() or (cand.get("alt", "").lower() == company_name.lower()):
                identity_tag = cand
                break

        # Collect and evaluate all links in container
        profile_candidates: list[tuple[float, str, Tag]] = []
        website_candidates: list[tuple[WebsiteEvidence, Tag]] = []

        all_anchors = list(container.find_all("a", href=True))
        if container.name == "a" and container.get("href"):
            all_anchors.append(container)
        parent_anchor = container.find_parent("a", href=True)
        if parent_anchor and parent_anchor.get("href") and parent_anchor not in all_anchors:
            all_anchors.append(parent_anchor)

        container_tags = list(container.find_all(True))
        identity_idx = container_tags.index(identity_tag) if identity_tag in container_tags else 0

        for a in all_anchors:
            href = a["href"].strip()
            a_text = a.get_text(" ", strip=True)
            cat = self.classify_link(href, a_text)

            if cat == LinkCategory.INTERNAL_DIRECTORY_PROFILE:
                full_url = urljoin(self.base_url, href)
                score = self._score_profile_link(a, full_url, a_text, company_name)

                # DOM Proximity factor as bounded supporting evidence (up to +10 bonus)
                if identity_tag and a in container_tags:
                    a_idx = container_tags.index(a)
                    idx_distance = abs(a_idx - identity_idx)
                    # Immediate successor or sibling bonus
                    if a_idx > identity_idx and idx_distance <= 4:
                        score += 10.0
                    else:
                        penalty = min(8.0, idx_distance * 0.5)
                        score -= penalty

                profile_candidates.append((score, full_url, a))

            elif cat == LinkCategory.EXTERNAL_COMPANY_WEBSITE:
                full_url = urljoin(self.base_url, href)
                w_ev = self.evaluate_website_evidence(a, full_url)
                website_candidates.append((w_ev, a))

        # Select detail URL with ambiguity preservation
        detail_url = None
        is_ambiguous = False

        if profile_candidates:
            # Sort by score descending
            profile_candidates.sort(key=lambda x: x[0], reverse=True)
            top_score, top_url, top_tag = profile_candidates[0]

            if len(profile_candidates) > 1:
                second_score, second_url, second_tag = profile_candidates[1]
                # If top and second are distinct URLs and score delta is < 10 points
                if top_url != second_url and (top_score - second_score) < 10.0:
                    # Candidates are equally credible / tied -> preserve ambiguity
                    is_ambiguous = True
                    detail_url = None
                elif top_score > 0:
                    detail_url = top_url
            elif top_score > 0:
                detail_url = top_url

        # Select website evidence
        best_website_evidence = WebsiteEvidence()
        best_website_url = None

        if website_candidates:
            # Prefer VERIFIED over SYNTACTICALLY_VALID
            website_candidates.sort(
                key=lambda x: (
                    x[0].state == WebsiteState.VERIFIED_OFFICIAL_WEBSITE,
                    x[0].state == WebsiteState.SYNTACTICALLY_VALID_URL,
                ),
                reverse=True,
            )
            best_website_evidence = website_candidates[0][0]
            if best_website_evidence.state != WebsiteState.UNAVAILABLE:
                best_website_url = best_website_evidence.url

        return DOMCardAssociation(
            company_name=company_name,
            detail_url=detail_url,
            website_url=best_website_url,
            website_evidence=best_website_evidence,
            evidence_snippet=raw_snippet,
            evidence_tier=EvidenceTier.TIER_3_CONTAINER_DOM,
            is_ambiguous=is_ambiguous,
        )

    def _score_profile_link(self, anchor: Tag, full_url: str, text: str, company_name: str) -> float:
        """Compute base evidence score for an internal profile candidate."""
        score = 0.0
        parsed = urlparse(full_url)
        path = (parsed.path or "").lower()
        clean_text = " ".join(text.strip().lower().split())

        # Directory token in path (+40)
        if any(tok in path for tok in PROFILE_PATH_TOKENS):
            score += 40.0

        # Profile action text (+30)
        if clean_text in PROFILE_ACTION_PHRASES:
            score += 30.0

        # Exact company name match (+35)
        if clean_text == company_name.lower():
            score += 35.0

        # Anchor wraps or contains heading (+25)
        if anchor.find(["h1", "h2", "h3", "h4", "h5", "h6", "strong", "b"]):
            score += 25.0

        # Semantic class/attribute on anchor (+10)
        a_cls = " ".join(anchor.get("class", [])).lower()
        if any(k in a_cls for k in ["profile", "detail", "exhibitor-link"]):
            score += 10.0

        return score
