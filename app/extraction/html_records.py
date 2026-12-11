import json
import re
from typing import Any, Optional
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin

from app.models.exhibitor import ExhibitorRecord
from app.extraction.normalizer import (
    normalize_record,
    normalize_api_record,
    normalize_company_name,
    normalize_website,
    is_domain_or_url,
    extract_all_emails,
    extract_all_phones,
)
from app.extraction.api_records import extract_api_records
from app.discovery.repeated_elements import find_repeated_elements


HALL_REGEX = re.compile(
    r"(?i)\b(?:hall|pavilion|hangar)\b\s*(?:no\.?|number|#)?\s*[:\-–]?\s*([A-Za-z0-9\-/]+)"
)
BOOTH_REGEX = re.compile(
    r"(?i)\b(?:stall|booth|stand|room)\b\s*(?:no\.?|number|#)?\s*[:\-–]?\s*([A-Za-z0-9\-/]+)"
)
HALL_BOOTH_COMBO_REGEX = re.compile(
    r"(?i)\bhall\s*([A-Za-z0-9\-/]+)\s*[/|]\s*([A-Za-z0-9\-/]+)"
)

ADDRESS_REGEX = re.compile(
    r"(?i)\b(?:address|registered\s+office|head\s+office|office)\s*[:\-–]\s*([^\n\r<]+)"
)
DESC_REGEX = re.compile(
    r"(?i)\b(?:company\s+description|description|about\s+the\s+company|about\s+company|about\s+us|profile)\s*[:\-–]\s*([^\n\r<]+)"
)
WEBSITE_LABEL_REGEX = re.compile(
    r"(?i)\b(?:website|web|site|url)\s*[:\-–]\s*([^\s<\"'>]+)"
)

EMAIL_REGEX = re.compile(
    r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+"
)
PHONE_REGEX = re.compile(
    r"(?:\+?\d{1,4}[-.\s]?)?(?:\(?\d{2,5}\)?[-.\s]?)?\d{3,5}[-.\s]?\d{3,5}"
)

INDIAN_STATES = {
    "andhra pradesh", "arunachal pradesh", "assam", "bihar", "chhattisgarh",
    "goa", "gujarat", "haryana", "himachal pradesh", "jharkhand", "karnataka",
    "kerala", "madhya pradesh", "maharashtra", "manipur", "meghalaya", "mizoram",
    "nagaland", "odisha", "punjab", "rajasthan", "sikkim", "tamil nadu",
    "telangana", "tripura", "uttar pradesh", "uttarakhand", "west bengal",
    "delhi", "new delhi", "chandigarh", "jammu and kashmir", "ladakh", "puducherry",
}

DISALLOWED_BOOTH_PRECEDING_WORDS = {
    "candle", "night", "tv", "coat", "plant", "bed", "bedroom", "living",
    "dining", "bath", "bathroom", "rest", "restroom", "fitting", "show",
    "showroom", "conference", "chat",
}

NON_BOOTH_WORDS = {
    "details", "detail", "info", "information", "no", "number", "location", "space",
    "furniture", "agate", "decor", "decorative", "accessories", "hardware", "lighting",
    "handicrafts", "textiles", "carpets", "garments", "jewellery", "tableware",
    "wares", "products", "category", "categories", "description", "profile",
    "name", "company", "exhibitor", "address", "city", "state", "country", "india",
    "available", "retail", "wholesale", "export", "exporter", "exporters",
}

GLOBAL_LAYOUT_TAGS = {"header", "footer", "nav", "aside"}
GLOBAL_LAYOUT_CLASS_KEYWORDS = [
    "site-footer", "site-header", "page-footer", "page-header",
    "main-footer", "main-header", "tg-footer", "tg-header",
    "footercolumn", "footer-widget", "topmenu", "topbar", "top-bar",
    "main_menu", "main-menu", "menu-main", "menu_container", "menu-container",
    "hover_menu", "menu-item", "nav-menu", "navbar",
    "contactinfo-box", "about-organizer", "organizer-contact",
    "offcanvas", "off-canvas", "drawer", "sidebar-menu", "mobile-menu",
    "tree-filter", "tree-filters", "tree-wrapper", "filtercontainer", "filter-container",
    "sidebar-filter", "filter-sidebar", "filter-panel", "filters-panel",
    "facet-panel", "facets-panel", "facet-sidebar", "aside__aside",
    "dropdown-menu", "dropdown-item", "goog-te", "translate", "lang-selector",
    "language-switcher", "language-selector", "lang-menu", "language-menu",
]


def _is_inside_global_layout(el) -> bool:
    for p in [el] + list(el.parents):
        if not getattr(p, "name", None) or p.name in ("html", "body", "[document]"):
            continue
        if p.name in GLOBAL_LAYOUT_TAGS:
            p_cls = " ".join(p.get("class", [])).lower()
            if any(k in p_cls for k in ["card-footer", "card-header", "ex-card-footer", "footer-label", "footer-side"]):
                continue
            return True
        p_cls = " ".join(p.get("class", [])).lower()
        if "row-offcanvas" in p_cls or "mat-drawer-content" in p_cls or "mat-drawer-container" in p_cls or "sidenav-content" in p_cls or "sidenav-container" in p_cls:
            continue
        p_id = str(p.get("id", "")).lower()
        combined = f"{p_cls} {p_id}"
        if any(kw in combined for kw in GLOBAL_LAYOUT_CLASS_KEYWORDS):
            if not any(res in combined for res in ["result", "filtered", "exhibitor", "company"]):
                return True
    return False

URL_LIKE_REGEX = re.compile(
    r"^(?:https?://|www\.)[a-zA-Z0-9\-.]+(?:/.*)?$",
    re.IGNORECASE
)
PLAIN_DOMAIN_REGEX = re.compile(
    r"^[a-z0-9\-]+\.(?:com|org|net|gov|edu|mil|int|info|biz)(?:/.*)?$"
)
DOMAIN_REGEX = re.compile(
    r"^(?:https?://)?(?:www\.)?[a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)*(?:\.[a-zA-Z]{2,})(?:/.*)?$"
)

SOCIAL_REGEX = re.compile(
    r"^(?:facebook|twitter|linkedin|instagram|youtube|pinterest|tiktok|snapchat|x|whatsapp|line|wechat|telegram|signal|xing|reddit|threads|tumblr)(?:-[a-z0-9]+)?$",
    re.IGNORECASE
)

BOOTH_ONLY_REGEX = re.compile(
    r"^(?:hall|stall|booth|stand|pavilion|confexhall|boulevard|passage)\b\s*(?:no\.?|number|#)?\s*[:\-–]?\s*[A-Za-z0-9.\-/]+(?:\s*(?:[/|,\-]|\s)\s*(?:hall|stall|booth|stand|pavilion|confexhall|boulevard|passage)?\s*(?:no\.?|number|#)?\s*[:\-–]?\s*[A-Za-z0-9.\-/]+)*$",
    re.IGNORECASE,
)

COMMON_STOP_WORDS = {
    "your", "our", "my", "or", "and", "the", "in", "on", "at", "by", "for",
    "from", "to", "with", "about", "more", "less", "we", "you", "they",
    "it", "this", "that", "all", "any", "some", "none", "not", "no", "yes",
}

DISALLOWED_EXACT_NAMES = {
    "exhibitor directory", "exhibitors directory", "directory", "exhibitor list",
    "exhibitors list", "list of exhibitors", "total visitors", "total exhibitors",
    "total participants", "total attendees", "the expo", "the exhibition",
    "the event", "the venue", "the conference", "e-badge", "e badge",
    "visitor badge", "download badge", "organizing company", "product categories",
    "product categories on display", "visitor profile", "visitor categories",
    "event agenda", "special events", "terms & conditions", "terms and conditions",
    "privacy policy", "disclaimer", "cookie policy", "expression of interest",
    "email address", "your name", "company name", "company", "phone number", "mobile number",
    "first name", "last name", "full name", "postal code", "zip code", "submit",
    "product", "products", "product name", "category", "categories", "hall", "hall number",
    "hall no", "booth", "booth number", "booth no", "stand", "stand number", "stand no",
    "country", "country name", "location", "serial number", "s.no", "sr.no", "sl.no",
    "read more read less", "stay connected", "stay in touch", "book your space now",
    "book your space", "book space now", "receive the latest news", "contact us",
    "quick links", "quick link", "about us", "home",
    "exhibitor", "exhibitors", "exhibit", "exhibitor registration", "exhibitor profile",
    "stall packages", "stall booking", "floor plan", "floorplan", "venue",
    "recommend page", "recommend page by email", "copy to clipboard", "copy link",
    "copy url", "share page", "share this page", "print page", "print this page",
    "add to calendar", "opening times", "opening hours", "themes & events",
    "planning & preparation", "press & media", "press information", "advert",
    "advertisement", "advertising", "sponsored", "texpertise network", "sustainability",
    "featured", "featured exhibitor", "featured exhibitors", "featured sponsor", "featured sponsors",
    "new exhibitor", "view", "view all", "see all", "learn more",
    "exhibitor feedback", "exhibitor enquiry", "exhibitor inquiry",
    "visitor enquiry", "visitor registration", "buyer registration",
    "enquire now", "enquiry now", "inquire now", "inquiry now",
    "become an exhibitor", "become a sponsor", "become a partner", "become an attendee",
    "exhibitor profiles", "exhibitor list", "exhibitors list", "exhibitor directory",
    "book your space", "book your stand", "book a pod", "get a pod", "sign up for newsletter",
    "reserve your stand", "reserve your space",
    "[email protected]", "[email protected]", "email protected",
    "amber", "blue", "cyan", "deep-orange", "deep orange", "deep-purple", "deep purple",
    "gray", "grey", "green", "light-blue", "light blue", "light-green", "light green",
    "lime", "orange", "pink", "purple", "red", "teal", "yellow", "indigo", "brown",
    "blue-grey", "blue grey",
    "light", "dark", "orientation", "position", "vertical", "horizontal", "layout", "default", "theme", "themes",
}

DISALLOWED_SUBSTRINGS = (
    "©", "copyright", "all rights reserved", "terms & conditions",
    "terms and conditions", "privacy policy", "cookie policy",
    "conclave", "masterclass", "b2b meet", "edition of", "roundtable",
    "panel discussion",
    "[email protected]", "email-protection", "cdn-cgi",
)

DISALLOWED_PREFIXES = (
    "about ", "contact ", "visitor ", "quick links", "list of ", "search ",
    "follow us", "copyright ", "click ", "download ", "organised by", "organized by",
    "sector partner", "supported by", "sort by", "sorted by", "filter by", "filtered by",
    "sort ", "filter ", "show ", "view ", "select ", "order by",
    "book your ", "book a ", "stay connected", "stay in touch", "follow us",
    "connect with", "get in touch", "join us", "subscribe", "receive the ",
    "sign up", "download the ", "download your ", "download our ", "get your ",
    "enter your ", "enter the ", "please enter", "enter email", "enter phone",
    "fill the ", "select your ", "choose your ", "type your ",
    "recommend page", "copy to ", "share this ", "share via ", "print this ",
    "to add companies",
    "become ", "become a ", "become an ",
    "exhibitor feedback", "exhibitor enquiry", "exhibitor inquiry",
    "visitor enquiry", "visitor registration", "buyer registration",
    "reserve your ", "get a pod",
    "exhibit in ", "exhibit at ", "exhibiting at ", "exhibit with ",
    "[email",
)

GENERIC_NAV_WORDS = {
    "home", "about", "about us", "contact", "contact us", "menu", "search",
    "login", "register", "privacy policy", "terms", "terms of use", "sitemap",
    "view profile", "profile", "read more", "view more", "more info", "website",
    "visit website", "click here", "details", "back", "next", "previous",
}

INVALID_NAME_WORDS = {
    "about", "registration", "visitor", "download", "downloads", "brochure",
    "floor plan", "floorplan", "media", "privacy", "terms", "contact", "login",
    "register", "schedule", "agenda", "venue", "guidelines", "manual",
    "exhibitor manual", "home", "menu", "search", "faq", "faqs", "view profile",
    "read more", "quick links", "links", "list of", "exhibitor list",
    "list of exhibitors", "search stall", "stall list", "stall directory",
    "navigation", "social media", "follow us", "all rights reserved", "copyright",
    "organised by", "organized by", "sector partner", "partner", "partners",
    "sponsor", "sponsors", "media partner", "supported by",
    "sort", "sort by", "sorted by", "filter", "filter by", "filters", "filtered by",
    "clear", "clear all", "reset", "apply", "submit", "select", "order by",
    "view all", "show all", "categories", "product categories",
    "why visit", "why attend", "why exhibit", "who should visit", "who should attend",
    "visitor profile", "exhibitor profile", "opening hours", "event schedule",
    "event dates", "fair dates", "how to reach", "dates and times",
    "advert", "advertisement", "advertising", "sponsored",
    "organisers", "organizers", "organiser", "organizer",
    "awards", "award", "sponsorship", "sponsorships", "sponsoring",
    "enquiry", "enquiries", "inquiry", "inquiries",
    "attend", "attending", "attendee", "attendees",
    "social media kit", "media kit", "press kit",
    "payment details", "payment detail", "payment", "payments",
    "photo & video gallery", "photo gallery", "video gallery", "gallery",
    "detailed agenda", "agenda", "speakers", "speaker", "keynote speakers",
    "pavilions", "pavilion", "country pavilions", "state pavilions",
    "conference stages", "stages", "stage",
    "venue map", "floor map", "site map", "route map", "hall map",
    "startup expo", "green bts", "behind the success",
    "programme at-a-glance", "programme", "program", "program at a glance",
}

COMMON_LANGUAGES = {
    "english", "french", "spanish", "italian", "german", "japanese",
    "korean", "mandarin chinese", "mandarin", "chinese", "portuguese",
    "russian", "hindi", "arabic", "bengali", "urdu", "indonesian",
    "marathi", "telugu", "turkish", "tamil", "vietnamese", "tagalog",
    "kannada", "gujarati", "polish", "ukrainian", "dutch", "greek",
    "czech", "swedish", "thai", "hungarian", "hebrew", "danish",
    "norwegian", "finnish", "malay", "persian", "punjabi", "malayalam",
}

CORP_ABBR_ENDINGS = (
    "ltd.", "pvt.", "inc.", "corp.", "co.", "llc.", "llp.", "gmbh.",
    "pty.", "plc.", "sa.", "bv.", "srl.", "s.a.", "b.v.", "p.l.c.",
)


def _is_valid_company_name(name: str) -> bool:
    if not name or len(name) < 2 or len(name) > 150:
        return False
    name_clean = " ".join(name.strip().split())
    name_lower = name_clean.lower()
    if name_lower in {"unknown", "n/a", "none", "null", "undefined"}:
        return False
    if name_lower in COMMON_LANGUAGES:
        return False
    if "[email" in name_lower or "email-protection" in name_lower or "cdn-cgi" in name_lower:
        return False
    if name_lower in GENERIC_NAV_WORDS or name_lower in INVALID_NAME_WORDS:
        return False
    if name_lower in COMMON_STOP_WORDS or name_lower in DISALLOWED_EXACT_NAMES:
        return False
    if any(k in name_lower for k in DISALLOWED_SUBSTRINGS):
        return False
    if any(name_lower.startswith(p) for p in DISALLOWED_PREFIXES):
        return False
    # Reject prompt strings or form field labels ending with colons or question marks
    if name_clean.endswith((":", "：", "?", "ï¼", ";")):
        return False
    # Reject common form field labels / prompts
    if any(k in name_lower for k in [
        "phone number", "telephone", "mobile number", "email address",
        "verification code", "negotiation date", "appointment date",
        "remarks", "captcha", "security code", "your name", "full name",
        "first name", "last name", "password", "user name", "username",
        "company name", "booth number", "stand number", "stall number",
    ]) and not any(name_lower.endswith(abbr) for abbr in CORP_ABBR_ENDINGS):
        return False
    # Reject directory titles, registration/feedback forms, and CTA phrases
    if re.search(r"^(?:our\s+|all\s+|key\s+|featured\s+|previous\s+|past\s+|confirmed\s+)?exhibitors?(?:\s+(?:&|and)\s+(?:partners?|sponsors?))?(?:\s+20\d\d)?$", name_lower):
        return False
    if re.search(r"^(?:previous|past|confirmed|featured)\s+(?:exhibitors?|sponsors?|partners?)(?:\s+(?:&|and)\s+(?:partners?|sponsors?))?(?:\s+20\d\d)?$", name_lower):
        return False
    if re.search(r"\b(?:exhibitors?|visitors?|buyers?)\s+(?:feedback|enquiry|enquiries|inquiry|inquiries|registration|portal)\b", name_lower):
        return False
    if re.search(r"\b(?:exhibitors?)\s+(?:list|directory|profiles?|catalog|catalogue)\b", name_lower):
        return False
    if re.search(r"\b(?:list\s+of\s+exhibitors|directory\s+of\s+exhibitors)\b", name_lower):
        return False
    if re.search(r"\bbecome\s+(?:an?\s+)?(?:exhibitor|sponsor|partner|attendee|speaker)\b", name_lower):
        return False
    if re.search(r"\b(?:why\s+exhibit|why\s+visit|why\s+attend)\b", name_lower):
        return False
    if re.search(r"\b(?:photo|video)\s+gallery\b", name_lower):
        return False
    if re.search(r"\b(?:payment\s+details?|bank\s+details?)\b", name_lower):
        return False
    if re.search(r"\b(?:social\s+media\s+kit|press\s+kit)\b", name_lower):
        return False
    if re.search(r"\b(?:programme|program)\s+at[\-\s]a[\-\s]glance\b", name_lower):
        return False
    if re.search(r"\b(?:detailed\s+agenda|event\s+agenda|conference\s+agenda)\b", name_lower):
        return False
    if re.search(r"\b(?:venue\s+map|floor\s+map|hall\s+map)\b", name_lower):
        return False
    if re.search(r"\b(?:book\s+(?:your\s+)?(?:space|stand|stall|pod)|reserve\s+(?:your\s+)?(?:space|stand|stall))\b", name_lower):
        return False
    if re.search(r"\b(?:exhibitors?|companies|brands?)\s*(?:&|and|\+)\s*(?:products?|services?|profiles?)\b", name_lower):
        return False
    if re.search(r"\b(?:take\s+part|participate\s+in|join\s+us|attend\s+the|register\s+now|book\s+now)\b", name_lower):
        return False
    # Reject generic event, summit, conference, and expo titles (e.g. 'Tech Summit', 'Global Expo 2026')
    if re.search(r"\b(?:tech|global|annual|international|national|regional|business|industry|trade|startup|ai|web3)\s+(?:summit|expo|conference|conclave|symposium|forum|exhibition)\b", name_lower) and not any(name_lower.endswith(abbr) for abbr in CORP_ABBR_ENDINGS):
        return False
    # Reject product category / industry sector listings (e.g. 'Agrochemicals & Intermediates', 'Dyes, Pigments, Textile Chemicals')
    if re.search(r"^(?:consultancy\s+services|financial\s+(?:&|and)\s+insurance\s+services|data\s+services|industry\s+association|water\s+treatment\s+chemicals|speciality\s+chemicals|fine\s+chemicals|plastics\s+additives|contract\s+manufacturing|custom\s+synthesis)\b", name_lower) and not any(name_lower.endswith(abbr) for abbr in CORP_ABBR_ENDINGS):
        return False
    if SOCIAL_REGEX.match(name_clean):
        return False
    if BOOTH_ONLY_REGEX.match(name_clean):
        return False
    if " @ " in name_clean or " presents " in name_lower:
        return False
    # Reject domains or URLs (e.g. tripeaztaxipartners.com, Www.Aarviengineering.in)
    if is_domain_or_url(name_clean):
        return False
    if URL_LIKE_REGEX.match(name_clean):
        return False
    if PLAIN_DOMAIN_REGEX.match(name_clean):
        return False
    if "/" in name_clean and "." in name_clean:
        parts = name_clean.split("/", 1)
        if any(parts[0].endswith(tld) for tld in [".com", ".org", ".net", ".info"]):
            return False
    if EMAIL_REGEX.search(name_clean):
        return False
    # Reject date strings (e.g. '22 October 2026', '23 October 2026')
    if re.search(r"\b\d{1,2}\s+(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{4}\b", name_lower):
        return False
    # Reject category counts / filter badges ending in count parentheses (e.g. '3D Laser Surface Texturing (3)', 'Automated Systems (25)')
    if re.search(r"\(\d+\)$", name_clean):
        return False
    # Reject prose sentences (ends with dot or exclamation and has 5+ words, unless ending in corp abbreviation)
    words = name_clean.split()
    is_corp_abbrev = any(name_lower.endswith(abbr) for abbr in CORP_ABBR_ENDINGS)
    if len(words) >= 5 and not is_corp_abbrev and (
        name_clean.endswith((".", "!"))
        or any(phrase in name_lower for phrase in ["to get the", "in your inbox", "check your spam", "click here", "welcome to"])
    ):
        return False
    # Reject phone numbers or digit-heavy strings
    digits = sum(c.isdigit() for c in name_clean)
    if digits >= 5 and (digits / len(name_clean) > 0.4):
        return False
    if digits >= 7:
        return False
    # Reject strings that are purely punctuation or symbols or have no alphabetic letters
    if not any(c.isalpha() for c in name_clean):
        return False
    # Reject physical venue and address strings
    if any(venue_kw in name_lower for venue_kw in [
        "exhibition centre", "exhibition center", "convention centre", "convention center",
        "trade centre", "trade center", "expo centre", "expo center", "parade ground",
        "fair ground", "fair grounds", "nr. isbt",
    ]):
        return False
    if re.search(r"\bsector\s*\d+\b", name_lower):
        return False
    return True


def _extract_from_card(card, source_url: str, base_host: str) -> ExhibitorRecord | None:
    card_cls = (" ".join(card.get("class", [])) + " " + card.get("id", "")).lower()
    if any(k in card_cls for k in ["advertising", "billboard", "adbox", "highlight-text", "lightbox"]):
        return None

    labeled_fields = {}
    for element in card.find_all(True):
        if element.find(["ul", "ol", "div", "table", "tbody"]):
            continue
        txt = element.get_text(" ", strip=True)
        field_match = re.match(
            r"^\s*(company\s*name|company|exhibitor|city|state|country|address|product\s*category|category|product|products|stand\s*no\.?|stand|booth\s*no\.?|booth|hall\s*no\.?|hall|contact\s*person|contact|email|phone|mobile\s*no\.?|mobile|tel)\s*[:\-–]\s*(.*?)\s*$",
            txt,
            re.IGNORECASE,
        )
        if field_match and field_match.group(2):
            field_name = " ".join(field_match.group(1).lower().split()).rstrip(".")
            val = field_match.group(2).strip()
            if field_name not in labeled_fields or len(val) < len(labeled_fields[field_name]):
                labeled_fields[field_name] = val

    # 1. Prefer explicit company labels over headings and action links.
    company_name = (
        labeled_fields.get("company name")
        or labeled_fields.get("company")
        or labeled_fields.get("exhibitor")
    )
    if not company_name or not _is_valid_company_name(company_name):
        company_name = None

    _CARD_BADGE_CLASS_MARKERS = (
        "badge", "tag", "chip", "pill", "ribbon", "flag", "status",
        "btn", "button", "icon", "nav", "cta",
    )
    _CARD_UI_BADGE_TEXTS = {
        "featured", "featured exhibitor", "featured exhibitors", "featured sponsor",
        "featured sponsors", "new", "new exhibitor", "sponsored", "sponsor",
        "view", "view all", "see all", "learn more", "read more",
    }

    def _is_badge_or_ui_element(el, text: str) -> bool:
        t_low = " ".join((text or "").strip().split()).lower()
        if t_low in _CARD_UI_BADGE_TEXTS:
            return True
        el_cls = (" ".join(el.get("class", [])) + " " + str(el.get("id", ""))).lower()
        if any(m in el_cls for m in _CARD_BADGE_CLASS_MARKERS):
            # Allow headings unless they explicitly carry badge/pill/ribbon/button classes
            if el.name in ("h1", "h2", "h3", "h4", "h5", "h6") and not any(
                b in el_cls for b in ("badge", "pill", "ribbon", "btn", "button", "tag", "chip")
            ):
                return False
            return True
        return False

    # Priority 1: Headings
    if not company_name:
        for h in card.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
            h_text = h.get_text(" ", strip=True)
            if _is_badge_or_ui_element(h, h_text):
                continue
            if _is_valid_company_name(h_text):
                company_name = h_text
                break

    # Priority 2: Elements with class or ID containing name, title, company, exhibitor, heading
    if not company_name:
        for el in card.find_all(True):
            if el.name in ["script", "style", "table", "tbody", "tr"]:
                continue
            el_cls = (" ".join(el.get("class", [])) + " " + el.get("id", "")).lower()
            if any(k in el_cls for k in ["name", "title", "company", "exhibitor", "heading"]):
                if any(ign in el_cls for ign in ["btn", "button", "icon"]):
                    continue
                el_text = el.get_text(" ", strip=True)
                if _is_badge_or_ui_element(el, el_text):
                    continue
                if _is_valid_company_name(el_text):
                    company_name = el_text
                    break

    # Priority 3: Non-URL anchor text
    if not company_name:
        candidate_anchors = []
        for a in card.find_all("a", href=True):
            a_text = a.get_text(" ", strip=True)
            if _is_badge_or_ui_element(a, a_text):
                continue
            if _is_valid_company_name(a_text):
                a_cls = " ".join(a.get("class", []))
                is_avatar = any(k in a_cls for k in ["avatar", "rounded-full", "h-1", "h-2", "w-1", "w-2"]) or (len(a_text) <= 2 and a_text.isupper())
                candidate_anchors.append((a_text, is_avatar, len(a_text)))
        if candidate_anchors:
            candidate_anchors.sort(key=lambda x: (not x[1], x[2]), reverse=True)
            company_name = candidate_anchors[0][0]

    # Priority 4: First non-metadata text string
    if not company_name:
        for line in card.stripped_strings:
            line_str = line.strip()
            if line_str.lower() in _CARD_UI_BADGE_TEXTS:
                continue
            if _is_valid_company_name(line_str):
                if (
                    not HALL_REGEX.search(line_str)
                    and not BOOTH_REGEX.search(line_str)
                ):
                    company_name = line_str
                    break

    # Priority 5: Image alt text (common in logo-based exhibitor directories)
    if not company_name:
        for img in card.find_all("img", alt=True):
            alt_text = img["alt"].strip()
            if _is_valid_company_name(alt_text) and alt_text.lower() not in {
                "logo", "image", "photo", "banner", "sponsor", "exhibitor",
                "media partner", "partner", "icon", "avatar", "placeholder",
            }:
                # If image has alt text, but the card has no other details at all:
                # require the alt text to look like a real company name (e.g. multi-word or capitalized or corporate suffix)
                # rather than a raw lowercase image file slug like "globus", "axis", "care", "dat", "ski", "half"
                has_card_metadata = bool(labeled_fields or card.find("a", href=True) or any(k in card.get_text() for k in ["hall", "booth", "stand", "stall"]))
                words = alt_text.split()
                is_legit_company = (
                    any(alt_text.lower().endswith(s) for s in CORP_ABBR_ENDINGS)
                    or (len(words) >= 2 and any(w[0].isupper() for w in words if w))
                    or (alt_text.isupper() and len(alt_text) >= 3)
                )
                if not has_card_metadata and not is_legit_company:
                    # Skip raw lowercase single-word image file slugs in image walls
                    continue
                company_name = alt_text
                break

    if not company_name or not _is_valid_company_name(company_name):
        return None

    # 2. Hall and Stall / Booth from structured elements, then card text
    card_text = card.get_text(" ", strip=True)
    hall = labeled_fields.get("hall no") or labeled_fields.get("hall")
    booth = (
        labeled_fields.get("stand no")
        or labeled_fields.get("stand")
        or labeled_fields.get("booth no")
        or labeled_fields.get("booth")
    )
    if hall and any(k in hall.lower() for k in ["booth", "stand", "stall", "|", ","]):
        if not booth:
            m_b = BOOTH_REGEX.search(hall)
            if m_b:
                booth = m_b.group(1).strip()
        m_h = HALL_REGEX.search(hall)
        if m_h:
            hall = m_h.group(1).strip()
        else:
            hall = re.split(r"[,|\-–]", hall)[0].strip()

    if hall and hall.lower() in {"details", "detail", "info", "information", "no", "number", "location"}:
        hall = None
    if booth and (booth.lower() in NON_BOOTH_WORDS or booth.lower() in {"details", "detail", "info", "information", "no", "number", "location", "space"}):
        booth = None

    # Priority 2a: Structured card footer or dedicated label elements
    for f_el in card.find_all(True):
        if f_el.name in ["script", "style", "table"]:
            continue
        el_cls = (" ".join(f_el.get("class", [])) + " " + f_el.get("id", "")).lower()
        if not any(k in el_cls for k in ["footer", "stand", "booth", "stall", "hall", "pavilion", "location"]):
            continue
        f_text = f_el.get_text(" ", strip=True)
        if not hall:
            hm = HALL_REGEX.search(f_text)
            if hm and hm.group(1).lower() not in {"details", "detail", "info", "information", "no", "number", "location"}:
                hall = hm.group(1).strip()
            elif any(k in el_cls for k in ["hall", "pavilion"]) and not any(k in f_text.lower() for k in ["stall", "booth", "stand", "table"]):
                cleaned_h = re.sub(r"(?i)^\s*(?:hall|pavilion|no\.?|#)\s*[:\-–]?\s*", "", f_text).strip()
                if cleaned_h and len(cleaned_h) <= 25 and cleaned_h.lower() not in {"details", "detail", "info", "information", "location", "no", "number"}:
                    hall = cleaned_h
        if not booth:
            bm = BOOTH_REGEX.search(f_text)
            if bm and bm.group(1).lower() not in {"details", "detail", "info", "information", "no", "number", "location", "space"}:
                booth = bm.group(1).strip()
            elif any(k in el_cls for k in ["stand", "booth", "stall"]) and not any(k in f_text.lower() for k in ["hall", "pavilion"]):
                cleaned_b = re.sub(r"(?i)^\s*(?:stand|booth|stall|no\.?|#)\s*[:\-–]?\s*", "", f_text).strip()
                if cleaned_b and len(cleaned_b) <= 25 and cleaned_b.lower() not in NON_BOOTH_WORDS and cleaned_b.lower() not in {"no", "number"}:
                    booth = cleaned_b

    # Priority 2b: Regex on card text
    if not hall:
        for hm in HALL_REGEX.finditer(card_text):
            h_cand = hm.group(1).strip()
            if h_cand.lower() not in {"details", "detail", "info", "information", "no", "number", "location"}:
                hall = h_cand
                break

    if not booth:
        for bm in BOOTH_REGEX.finditer(card_text):
            start = bm.start()
            prefix = card_text[:start].strip().split()
            if prefix and prefix[-1].lower() in DISALLOWED_BOOTH_PRECEDING_WORDS:
                continue
            b_cand = bm.group(1).strip()
            b_lower = b_cand.lower()
            if b_lower in NON_BOOTH_WORDS or b_lower in {"details", "detail", "info", "information", "no", "number", "location", "space"}:
                continue
            if b_cand.isalpha() and len(b_cand) >= 4:
                matched_str = bm.group(0)
                if not any(sep in matched_str.lower() for sep in [":", "#", "no.", "no ", "number"]):
                    continue
            booth = b_cand
            break

    # Check for combined "HALL 1GF / 1G-A4" pattern
    if not hall or not booth:
        combo = HALL_BOOTH_COMBO_REGEX.search(card_text)
        if combo:
            hall = hall or combo.group(1).strip()
            booth = booth or combo.group(2).strip()

    # If hall or booth still missing, check immediate parent container if card is a partial section
    if (not hall or not booth) and card.parent:
        parent = card.parent
        if parent.name in ["div", "li", "section"] and len(parent.find_all(["article", "tr"])) <= 1:
            parent_text = parent.get_text(" ", strip=True)
            if not hall:
                hm = HALL_REGEX.search(parent_text)
                if hm:
                    hall = hm.group(1).strip()
            if not booth:
                bm = BOOTH_REGEX.search(parent_text)
                if bm:
                    booth = bm.group(1).strip()
            if not hall or not booth:
                combo = HALL_BOOTH_COMBO_REGEX.search(parent_text)
                if combo:
                    hall = hall or combo.group(1).strip()
                    booth = booth or combo.group(2).strip()

    # Check location element if hall or booth missing (e.g. location-text "12.1, F03")
    if not hall or not booth:
        loc_el = card.select_one("[class*='location-text'], [class*='location']")
        if loc_el:
            loc_t = loc_el.get_text(" ", strip=True)
            if "," in loc_t:
                parts = [p.strip() for p in loc_t.split(",", 1)]
                if parts[0] and not hall:
                    hall = parts[0]
                if len(parts) > 1 and parts[1] and not booth:
                    booth = parts[1]

    # 3. Location, City, State, Country, Categories from structured rows
    city = labeled_fields.get("city")
    state = labeled_fields.get("state")
    country = labeled_fields.get("country")
    address = labeled_fields.get("address")
    categories = []
    for category_field in ("product category", "category", "product", "products"):
        category_text = labeled_fields.get(category_field)
        if category_text:
            for category in re.split(r"[,;/]+", category_text):
                category = category.strip()
                if category and category not in categories:
                    categories.append(category)

    # Priority 3a: Extract from structured info rows or icon rows
    for row in card.select(".ex-info-row, [class*='info-row'], [class*='contact-row'], [class*='detail-row']"):
        row_text = row.get_text(" ", strip=True)
        icons = [cls for i_el in row.find_all(["i", "svg", "span"]) for cls in i_el.get("class", [])]

        # Location / Address
        if any(ic in icons for ic in ["fa-location-dot", "fa-map-marker", "fa-map-pin", "fa-location-arrow", "fa-city"]) or "location" in row_text.lower():
            if not address:
                address = row_text
            if "," in row_text:
                parts = [p.strip() for p in row_text.split(",", 1)]
                city = city or parts[0]
                cand_st = parts[1].strip()
                if cand_st.lower() in INDIAN_STATES:
                    state = state or cand_st
                    country = country or "India"
            elif row_text.lower() in INDIAN_STATES:
                state = state or row_text
                country = country or "India"

        # Categories from info row
        if any(ic in icons for ic in ["fa-layer-group", "fa-boxes", "fa-tags", "fa-tag"]) or "product category:" in row_text.lower() or "category:" in row_text.lower():
            cat_text = re.sub(r"(?i)^.*(?:product\s+category|category)\s*:\s*", "", row_text).strip()
            if cat_text:
                for c in re.split(r"[,;/]+", cat_text):
                    c_clean = c.strip()
                    if c_clean and c_clean not in categories:
                        categories.append(c_clean)

    # Priority 3b: Categories from tags / badges / type
    for tag_el in card.find_all(True):
        if tag_el.name in ["script", "style", "table"]:
            continue
        t_cls = (" ".join(tag_el.get("class", [])) + " " + tag_el.get("id", "")).lower()
        if not any(k in t_cls for k in ["ex-tag", "product-tag", "category-tag", "grid__type", "grid__category", "company-type", "exhibitor-type", "eyebrow"]):
            continue
        if any(toggle_cls in t_cls for toggle_cls in ["ex-tag-toggle", "toggle"]):
            continue
        t_text = tag_el.get_text(" ", strip=True)
        if (
            t_text
            and not t_text.startswith("+")
            and not any(w in t_text.lower() for w in ["show more", "show less", "more", "less"])
            and t_text not in categories
            and t_text != company_name
            and t_text != booth
            and len(t_text) <= 50
        ):
            categories.append(t_text)

    # 4. Website, Detail URL, Email, Phone
    website = None
    detail_url = None
    email = None
    emails = []
    phone = None
    phones = []

    card_anchors = list(card.find_all("a", href=True))
    if card.name == "a" and card.get("href"):
        card_anchors.append(card)
    parent_a = card.find_parent("a", href=True)
    if parent_a:
        card_anchors.append(parent_a)

    for a in card_anchors:
        href = a["href"].strip()
        if not href or href.startswith("#"):
            continue

        if href.startswith("javascript:"):
            # Check for remote modal or detail navigation function calls
            js_modal_m = re.search(
                r"""(?:openRemoteModal|openModal|showModal|loadModal|viewProfile|showDetail|showExhibitor|openExhibitor|loadExhibitor|openProfile)\s*\(\s*['"]([^'"]+)['"]""",
                href,
                re.IGNORECASE,
            )
            if js_modal_m:
                cand_path = js_modal_m.group(1).strip()
                if cand_path and not cand_path.startswith(("javascript:", "#")):
                    full_modal_url = urljoin(source_url, cand_path)
                    parsed_modal = urlparse(full_modal_url)
                    if parsed_modal.netloc.lower() == base_host:
                        if not detail_url:
                            detail_url = full_modal_url
                    elif not website:
                        website = full_modal_url
            continue

        if _is_inside_global_layout(a):
            continue

        if href.lower().startswith("mailto:"):
            for em in extract_all_emails(href):
                if em not in emails:
                    emails.append(em)
            if not email and emails:
                email = emails[0]
            continue

        if href.lower().startswith("tel:"):
            for ph in extract_all_phones(href, country=country):
                if ph not in phones:
                    phones.append(ph)
            if not phone and phones:
                phone = phones[0]
            continue

        if any(ign in href.lower() for ign in ["cdn-cgi", "email-protection"]):
            continue

        full_url = urljoin(source_url, href)
        parsed_url = urlparse(full_url)
        link_host = parsed_url.netloc.lower()
        a_text = a.get_text(" ", strip=True)

        if "[email" in a_text.lower():
            continue

        is_external = bool(link_host and base_host and link_host != base_host)

        if is_external:
            if not website:
                website = full_url
        else:
            norm_a_text = normalize_company_name(a_text) if a_text else ""
            norm_c_name = normalize_company_name(company_name) if company_name else ""
            if (
                any(k in full_url.lower() for k in ["/co/", "/co?", "exhibitor", "company", "profile", "stand", "booth", "detail"])
                or any(k in a_text.lower() for k in ["profile", "view", "detail", "more"])
                or (norm_c_name and norm_a_text and norm_c_name == norm_a_text)
            ):
                if not detail_url:
                    detail_url = full_url
            elif DOMAIN_REGEX.match(a_text) and not website:
                website = full_url

    # Check data attributes and onclick for detail URL if not found in standard hrefs
    if not detail_url:
        for el in [card] + card.find_all(True):
            cand_path = (
                el.get("data-url")
                or el.get("data-href")
                or el.get("data-detail-url")
                or el.get("data-modal-url")
                or el.get("data-slug")
            )
            if cand_path and isinstance(cand_path, str):
                cand_path = cand_path.strip()
                if cand_path and not cand_path.startswith(("#", "javascript:")):
                    full_u = urljoin(source_url, cand_path)
                    if urlparse(full_u).netloc.lower() == base_host:
                        detail_url = full_u
                        break
            onclick_val = el.get("onclick")
            if onclick_val and isinstance(onclick_val, str):
                onclick_m = re.search(
                    r"""(?:openRemoteModal|openModal|showModal|loadModal|viewProfile|showDetail|showExhibitor|openExhibitor|loadExhibitor|openProfile|location\.href\s*=|window\.open)\s*(?:\(\s*|\s*=\s*)['"]([^'"]+)['"]""",
                    onclick_val,
                    re.IGNORECASE,
                )
                if onclick_m:
                    cand_onclick = onclick_m.group(1).strip()
                    if cand_onclick and not cand_onclick.startswith(("#", "javascript:")):
                        full_u = urljoin(source_url, cand_onclick)
                        if urlparse(full_u).netloc.lower() == base_host:
                            detail_url = full_u
                            break

    # Fallback text website, email, and phone from card text
    if not website:
        web_label_m = re.search(
            r"(?i)\b(?:website|web|url|site)\s*[:\-–]?\s*([a-zA-Z0-9\-.]+\.[a-zA-Z]{2,}(?:/[^\s<\"']*)?)",
            card_text,
        )
        if web_label_m:
            cand_web = web_label_m.group(1).strip()
            if is_domain_or_url(cand_web):
                website = cand_web

    if not website:
        for el in card.find_all(True):
            if el.name in ["script", "style", "table"]:
                continue
            el_cls = (" ".join(el.get("class", [])) + " " + el.get("id", "")).lower()
            if any(k in el_cls for k in ["website", "web-box", "web-link", "site-link"]):
                el_t = el.get_text(" ", strip=True)
                el_t = re.sub(r"(?i)^\s*(?:website|web|url|site)\s*[:\-–]?\s*", "", el_t).strip()
                if is_domain_or_url(el_t):
                    website = el_t
                    break

    # Fallback address from card text or elements
    if not address:
        addr_m = ADDRESS_REGEX.search(card_text)
        if addr_m:
            cand_addr = addr_m.group(1).strip()
            cand_addr = re.sub(r"(?i)\s+(?:booth|hall|stall|website|web|phone|email)\b.*$", "", cand_addr).strip()
            if len(cand_addr) >= 5:
                address = cand_addr

    if not address:
        for el in card.find_all(True):
            if el.name in ["script", "style", "table"]:
                continue
            el_cls = (" ".join(el.get("class", [])) + " " + el.get("id", "")).lower()
            if any(k in el_cls for k in ["address", "location-address", "company-address", "postal"]):
                el_t = el.get_text(" ", strip=True)
                el_t = re.sub(r"(?i)^\s*address\s*[:\-–]\s*", "", el_t).strip()
                if el_t and len(el_t) >= 5 and not el_t.lower().startswith(("phone", "email", "website", "hall", "stall")):
                    address = el_t
                    break

    # Fallback description from card text or elements
    description = None
    desc_m = DESC_REGEX.search(card_text)
    if desc_m:
        cand_desc = desc_m.group(1).strip()
        if len(cand_desc) >= 10:
            description = cand_desc

    if not description:
        for el in card.find_all(True):
            if el.name in ["script", "style", "table"]:
                continue
            el_cls = (" ".join(el.get("class", [])) + " " + el.get("id", "")).lower()
            if any(k in el_cls for k in ["company-description", "company-desc", "company-bio", "about-us", "-item__copy", "result-item__copy"]):
                el_t = el.get_text(" ", strip=True)
                el_t = re.sub(r"(?i)^\s*(?:company\s+description|description|about\s+us)\s*[:\-–]\s*", "", el_t).strip()
                if el_t and len(el_t) >= 15:
                    description = el_t
                    break

    if not description:
        for p in card.find_all("p"):
            p_text = p.get_text(" ", strip=True)
            if len(p_text) >= 20 and not re.match(
                r"(?i)^\s*(?:company\s+name|city|state|country|contact\s+person|email|mobile(?:\s+no\.?)?|phone(?:\s+no\.?)?|product\s+category|category|stand\s+no\.?)\s*:",
                p_text,
            ) and not any(k in p_text.lower() for k in ["booth", "hall", "stand", "copyright", "privacy", "cookie", "learn more", "view profile"]):
                description = p_text
                break

    if labeled_fields.get("email"):
        for em in extract_all_emails(labeled_fields["email"]):
            if em not in emails:
                emails.append(em)
        if not email and emails:
            email = emails[0]

    phone_cand = (
        labeled_fields.get("mobile no")
        or labeled_fields.get("mobile")
        or labeled_fields.get("phone")
        or labeled_fields.get("tel")
    )
    if phone_cand:
        for ph in extract_all_phones(phone_cand, country=country):
            if ph not in phones:
                phones.append(ph)
        if not phone and phones:
            phone = phones[0]

    for em in extract_all_emails(card_text):
        if em not in emails:
            emails.append(em)
    if not email and emails:
        email = emails[0]

    for ph in extract_all_phones(card_text, country=country):
        if ph not in phones:
            phones.append(ph)
    if not phone and phones:
        phone = phones[0]

    if booth:
        booth_clean = booth.strip().lower()
        if booth_clean in {
            "ing", "and", "the", "to", "in", "at", "of", "a", "an", "is",
            "are", "as", "by", "for", "with", "from", "on", "no", "not",
            "number", "space", "stand", "booth", "stall",
        }:
            booth = None
    if hall:
        hall_clean = hall.strip().lower()
        if hall_clean in {
            "ing", "and", "the", "to", "in", "at", "of", "a", "an", "is",
            "are", "as", "by", "for", "with", "from", "on", "no", "not",
            "number", "hall", "pavilion", "location",
        }:
            hall = None

    raw_record = ExhibitorRecord(
        company_name=company_name,
        hall=hall,
        booth=booth,
        website=website,
        address=address,
        country=country,
        city=city,
        state=state,
        category=categories,
        products=categories,
        description=description,
        detail_url=detail_url,
        email=email,
        emails=emails,
        phone=phone,
        phones=phones,
        source_url=source_url,
        confidence=0.85,
    )
    return normalize_record(raw_record)


def _extract_from_tables(
    soup: BeautifulSoup,
    source_url: str,
    exclude_containers: list | None = None,
    context_out: list | None = None,
) -> list[ExhibitorRecord]:
    records = []
    last_table_schema = None
    exclude_container_ids = {id(c) for c in exclude_containers} if exclude_containers else set()

    for table in soup.find_all("table"):
        if exclude_container_ids and any(id(p) in exclude_container_ids for p in table.parents):
            continue
        # Skip form tables (tables used for input forms / contact forms)
        # Note: ASP.NET WebForms wraps the entire document in a single <form id="form1">.
        # Only skip if the table itself contains form controls, or if it is a small table inside an actual input form.
        if len(table.find_all(["input", "textarea", "select"])) >= 2:
            continue
        all_table_rows = table.find_all("tr")
        if not all_table_rows:
            continue
        parent_form = table.find_parent("form")
        if parent_form is not None:
            form_inputs = parent_form.find_all(["input", "textarea", "select"])
            if len(all_table_rows) < 5 and len(form_inputs) >= 2:
                continue

        best_header_idx = None
        best_schema = None
        best_score = 0

        # Scan candidate header rows in the first 5 rows (handling title banners / multi-row headers)
        for r_idx, r_cand in enumerate(all_table_rows[:5]):
            cells = r_cand.find_all(["th", "td"])
            headers = [th.get_text(" ", strip=True).lower() for th in cells]
            if not headers:
                continue

            # If this row is a 1-cell title banner (e.g. <td colspan="3">LIST OF EXHIBITORS</td>)
            # while the table has multiple columns, skip it as a column header
            if len(headers) == 1 and len(all_table_rows) > 1:
                if any(len(next_r.find_all(["th", "td"])) > 1 for next_r in all_table_rows[r_idx + 1:r_idx + 4]):
                    continue

            company_idx = None
            booth_idx = None
            hall_idx = None
            web_idx = None
            email_idx = None
            phone_idx = None
            address_idx = None
            country_idx = None
            product_idx = None
            score = 0

            for idx, h in enumerate(headers):
                if any(k in h for k in ["website", "web", "url", "domain"]):
                    if web_idx is None:
                        web_idx = idx
                        score += 2
                elif any(k in h for k in ["product", "products", "category", "categories", "segment", "profile"]):
                    if product_idx is None:
                        product_idx = idx
                        score += 2
                elif any(k in h for k in ["country", "nation", "origin"]):
                    if country_idx is None:
                        country_idx = idx
                        score += 2
                elif any(k in h for k in ["company", "exhibitor", "firm", "participant", "name", "organization"]):
                    if company_idx is None:
                        company_idx = idx
                        score += 3
                elif any(k in h for k in ["stall", "booth", "stand"]):
                    if booth_idx is None:
                        booth_idx = idx
                        score += 2
                elif any(k in h for k in ["hall", "pavilion", "location", "hangar"]):
                    if hall_idx is None:
                        hall_idx = idx
                        score += 1
                elif any(k in h for k in ["address", "street", "city", "state", "postal", "zip"]):
                    if address_idx is None:
                        address_idx = idx
                        score += 1
                elif "email" in h:
                    if email_idx is None:
                        email_idx = idx
                        score += 2
                elif any(k in h for k in ["phone", "mobile", "contact"]):
                    if phone_idx is None:
                        phone_idx = idx
                        score += 1
                elif any(k in h for k in ["s.no", "sr.no", "sl.no", "s no", "serial", "no."]):
                    score += 1

            if any(cell.name == "th" for cell in cells):
                score += 1

            if company_idx is not None and score > best_score:
                best_score = score
                best_header_idx = r_idx

                # Check for multi-column (dual-column / parallel) tables: e.g. [Company, Booth, Company, Booth]
                def _is_company_h(text: str) -> bool:
                    if any(k in text for k in [
                        "contact", "person", "representative", "manager", "director",
                        "website", "web", "url", "domain", "link",
                        "email", "phone", "mobile",
                        "product", "item", "service", "brand", "category",
                        "booth", "stall", "stand", "hall", "address", "country", "city", "state"
                    ]):
                        return False
                    return any(k in text for k in ["company", "exhibitor", "firm", "participant", "name", "organization", "agency"])

                company_indices = [
                    idx for idx, h in enumerate(headers)
                    if _is_company_h(h)
                ]
                if len(company_indices) > 1:
                    schema_groups = []
                    for i, c_start in enumerate(company_indices):
                        next_c = company_indices[i + 1] if i + 1 < len(company_indices) else len(headers)
                        window_range = range(c_start, next_c)

                        b_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["stall", "booth", "stand"])), None)
                        h_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["hall", "pavilion", "location", "hangar"])), None)
                        w_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["website", "web", "url", "domain"])), None)
                        em_idx = next((idx for idx in window_range if "email" in headers[idx]), None)
                        ph_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["phone", "mobile", "contact"])), None)
                        a_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["address", "street", "city", "state", "postal", "zip"])), None)
                        ctry_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["country", "nation", "origin"])), None)
                        p_idx = next((idx for idx in window_range if any(k in headers[idx] for k in ["product", "products", "category", "categories", "segment", "profile"])), None)

                        schema_groups.append((c_start, b_idx, h_idx, w_idx, em_idx, ph_idx, a_idx, ctry_idx, p_idx))
                    best_schema = schema_groups
                else:
                    best_schema = [(company_idx, booth_idx, hall_idx, web_idx, email_idx, phone_idx, address_idx, country_idx, product_idx)]

        if best_header_idx is not None:
            last_table_schema = best_schema
            schema_groups = best_schema
            rows = all_table_rows[best_header_idx + 1:]
        elif last_table_schema is not None:
            # Continuation table in paginated/tabbed directory layout
            schema_groups = last_table_schema if isinstance(last_table_schema, list) else [last_table_schema]
            rows = all_table_rows
        else:
            # Check for HTML5 data-* attribute backed rows (e.g. <tr data-name="..." data-booth="...">)
            data_attr_rows = []
            for r in all_table_rows:
                attrs = r.attrs
                name = (
                    attrs.get("data-name")
                    or attrs.get("data-company")
                    or attrs.get("data-title")
                    or attrs.get("data-exhibitor")
                    or attrs.get("data-firm")
                )
                if name and _is_valid_company_name(name.strip()):
                    booth = (
                        attrs.get("data-booth")
                        or attrs.get("data-stand")
                        or attrs.get("data-stall")
                    )
                    hall = (
                        attrs.get("data-hall")
                        or attrs.get("data-pavilion")
                    )
                    country = (
                        attrs.get("data-country")
                        or attrs.get("data-location")
                        or attrs.get("data-city")
                    )
                    category = (
                        attrs.get("data-sector")
                        or attrs.get("data-category")
                        or attrs.get("data-segment")
                    )
                    website = (
                        attrs.get("data-url")
                        or attrs.get("data-website")
                        or attrs.get("data-link")
                    )
                    data_attr_rows.append(
                        normalize_record(
                            ExhibitorRecord(
                                company_name=name.strip(),
                                booth=booth.strip() if booth else None,
                                hall=hall.strip() if hall else None,
                                country=country.strip() if country else None,
                                category=[category.strip()] if category else [],
                                website=website.strip() if website else None,
                                source_url=source_url,
                                confidence=0.9,
                            )
                        )
                    )
            if len(data_attr_rows) >= 3:
                records.extend(data_attr_rows)
                continue

            # Headerless table detection
            all_table_rows = table.find_all("tr")
            if len(all_table_rows) >= 5:
                sample_rows = all_table_rows[:30]
                col_scores = {}
                for r in sample_rows:
                    cols = r.find_all(["td", "th"])
                    for c_idx, c in enumerate(cols):
                        txt = c.get_text(" ", strip=True)
                        if c_idx not in col_scores:
                            col_scores[c_idx] = {"total": 0, "valid": 0}
                        col_scores[c_idx]["total"] += 1
                        if _is_valid_company_name(txt):
                            col_scores[c_idx]["valid"] += 1
                best_idx = None
                best_ratio = 0.0
                for c_idx, sc in col_scores.items():
                    if sc["total"] >= 3:
                        ratio = sc["valid"] / sc["total"]
                        if ratio >= 0.5 and ratio > best_ratio:
                            best_ratio = ratio
                            best_idx = c_idx
                if best_idx is not None:
                    company_idx = best_idx
                    country_idx = None
                    product_idx = None
                    rows = all_table_rows
                    schema_groups = [(company_idx, booth_idx, hall_idx, web_idx, email_idx, phone_idx, address_idx, country_idx, product_idx)]
                    last_table_schema = schema_groups
                else:
                    continue
            else:
                continue

        # Check if table data rows have an unlabelled leading index/serial-number column
        # e.g., Header has: [Company, Booth, Country] (len 3), while data rows have: [1, Acme Corp, A-101, India] (len 4)
        col_offset = 0
        first_group = schema_groups[0] if schema_groups else None
        first_c_idx = first_group[0] if first_group else None
        if len(rows) > 0 and first_c_idx is not None:
            sample_data_cells = [r.find_all(["td", "th"]) for r in rows[:10]]
            sample_data_cells = [c for c in sample_data_cells if len(c) > first_c_idx + 1]
            if sample_data_cells:
                shifted_matches = sum(
                    1 for c in sample_data_cells
                    if c[0].get_text(" ", strip=True).rstrip(".").isdigit()
                    and not _is_valid_company_name(c[first_c_idx].get_text(" ", strip=True))
                    and _is_valid_company_name(c[first_c_idx + 1].get_text(" ", strip=True))
                )
                if shifted_matches >= min(2, len(sample_data_cells)):
                    col_offset = 1

        effective_groups = []
        for (c_idx, b_idx, h_idx, w_idx, em_idx, ph_idx, a_idx, ctry_idx, p_idx) in schema_groups:
            effective_groups.append((
                c_idx + col_offset if c_idx is not None else None,
                b_idx + col_offset if b_idx is not None else None,
                h_idx + col_offset if h_idx is not None else None,
                w_idx + col_offset if w_idx is not None else None,
                em_idx + col_offset if em_idx is not None else None,
                ph_idx + col_offset if ph_idx is not None else None,
                a_idx + col_offset if a_idx is not None else None,
                ctry_idx + col_offset if ctry_idx is not None else None,
                p_idx + col_offset if p_idx is not None else None,
            ))

        for row in rows:
            cols = row.find_all(["td", "th"])
            for (c_idx, b_idx, h_idx, w_idx, em_idx, ph_idx, a_idx, ctry_idx, p_idx) in effective_groups:
                if c_idx is None or len(cols) <= c_idx:
                    continue
                name = cols[c_idx].get_text(" ", strip=True)
                if not _is_valid_company_name(name):
                    continue

                booth = cols[b_idx].get_text(" ", strip=True) if b_idx is not None and len(cols) > b_idx else None
                hall = cols[h_idx].get_text(" ", strip=True) if h_idx is not None and len(cols) > h_idx else None
                address = cols[a_idx].get_text(" ", strip=True) if a_idx is not None and len(cols) > a_idx else None
                country = cols[ctry_idx].get_text(" ", strip=True) if ctry_idx is not None and len(cols) > ctry_idx else None

                # Split combined hall and booth column (e.g. "6-D291 (E)" -> Hall 6, Booth D291 (E))
                if (hall and booth and hall == booth) or (booth and not hall):
                    m_combo = re.match(r"^(?:hall\s*)?(\d+)\s*[-/]\s*([A-Za-z0-9\(\)\s\.\-]+)$", (booth or hall).strip(), re.I)
                    if m_combo:
                        hall = f"Hall {m_combo.group(1)}"
                        booth = m_combo.group(2).strip()

                # Clean hall and booth against header leakage or dummy dash
                if hall:
                    hall_clean = hall.strip().lower()
                    if hall_clean in {"number", "no", "details", "hall", "hall no", "hall number", "-", "n/a", "none"}:
                        hall = None
                    elif hall_clean in {"ing", "and", "the", "to", "in", "at", "of", "a", "an", "is"}:
                        hall = None
                if booth:
                    booth_clean = booth.strip().lower()
                    if booth_clean in {"number", "no", "details", "booth", "booth no", "booth number", "stand", "stand no", "stand number", "-", "n/a", "none"}:
                        booth = None
                    elif booth_clean in {"ing", "and", "the", "to", "in", "at", "of", "a", "an", "is"}:
                        booth = None
                if country:
                    country_clean = country.strip()
                    if country_clean in {"-", "N/A", "n/a", "None", "null"}:
                        country = None
                    else:
                        country = country_clean

                product_raw = cols[p_idx].get_text(" ", strip=True) if p_idx is not None and len(cols) > p_idx else None
                products = []
                if product_raw:
                    p_clean = product_raw.strip()
                    if p_clean not in {"-", "N/A", "n/a", "None", "null"}:
                        products = [p.strip() for p in re.split(r"[,;/]+", p_clean) if p.strip()]

                web = None
                if w_idx is not None and len(cols) > w_idx:
                    a = cols[w_idx].find("a", href=True)
                    web = urljoin(source_url, a["href"]) if a else cols[w_idx].get_text(" ", strip=True)

                email = cols[em_idx].get_text(" ", strip=True) if em_idx is not None and len(cols) > em_idx else None
                phone = cols[ph_idx].get_text(" ", strip=True) if ph_idx is not None and len(cols) > ph_idx else None

                detail_url = None
                a_co = cols[c_idx].find("a", href=True)
                if a_co and not _is_inside_global_layout(a_co):
                    href = a_co["href"].strip()
                    if href and not href.startswith(("#", "javascript:")):
                        full_u = urljoin(source_url, href)
                        parsed_u = urlparse(full_u)
                        link_h = parsed_u.netloc.lower()
                        base_h = urlparse(source_url).netloc.lower()
                        if link_h == base_h:
                            detail_url = full_u
                        elif not web:
                            web = full_u

                rec_tbl = normalize_record(ExhibitorRecord(
                    company_name=name,
                    booth=booth,
                    hall=hall,
                    website=web,
                    address=address,
                    country=country,
                    category=products,
                    products=products,
                    email=email,
                    phone=phone,
                    detail_url=detail_url,
                    source_url=source_url,
                    confidence=0.9,
                ))
                records.append(rec_tbl)
                if context_out is not None:
                    th_hdrs = [th.get_text(" ", strip=True) for th in table.find_all("th")]
                    context_out.append((row, th_hdrs, len(records) - 1))
    # Deduplicate and enrich records across multiple tables on the page
    merged: dict[str, ExhibitorRecord] = {}
    merged_ctx: dict[str, Any] = {}
    for idx, r in enumerate(records):
        k = normalize_company_name(r.company_name).lower()
        if k not in merged:
            merged[k] = r
            if context_out is not None and idx < len(context_out):
                merged_ctx[k] = context_out[idx]
        else:
            existing = merged[k]
            if not existing.booth and r.booth:
                existing.booth = r.booth
            if not existing.hall and r.hall:
                existing.hall = r.hall
            if not existing.country and r.country:
                existing.country = r.country
            if not existing.website and r.website:
                existing.website = r.website
            if not existing.category and r.category:
                existing.category = r.category
    if context_out is not None:
        context_out[:] = [merged_ctx[k] for k in merged.keys() if k in merged_ctx]
    return list(merged.values())


def _extract_from_lists(
    soup: BeautifulSoup,
    source_url: str,
    base_host: str,
    exclude_containers: list | None = None,
    context_out: list | None = None,
) -> list[ExhibitorRecord]:
    records: list[ExhibitorRecord] = []
    seen_names = set()
    exclude_container_ids = {id(c) for c in exclude_containers} if exclude_containers else set()

    for list_el in soup.find_all(["ul", "ol"]):
        if _is_inside_global_layout(list_el):
            continue
        if exclude_container_ids and any(id(p) in exclude_container_ids for p in list_el.parents):
            continue
        # Skip lists inside forms (e.g. faceted search / category selection checkboxes)
        if list_el.find_parent("form") is not None:
            continue
        # Skip lists that contain multiple form controls
        if len(list_el.find_all(["input", "select", "textarea"])) >= 2:
            continue
        lis = list_el.find_all("li", recursive=False)
        if len(lis) < 5:
            continue
        # Skip lists where items are key-value metadata fields (e.g. within an exhibitor card)
        sample_lis = [li.get_text(" ", strip=True) for li in lis[:10]]
        metadata_match_count = sum(
            1 for txt in sample_lis
            if re.match(r"^\s*(?:email|contact|phone|mobile|tel|address|city|state|country|hall|stand|booth|product|products|category|fax|web|website)\s*[:\-–]", txt, re.I)
        )
        if metadata_match_count >= 2:
            continue
        valid_lis = []
        for li in lis:
            if _is_inside_global_layout(li):
                continue
            rec = _extract_from_card(li, source_url, base_host)
            if rec and rec.company_name and _is_valid_company_name(rec.company_name):
                valid_lis.append((rec, li))
        if len(valid_lis) >= 5 and (len(valid_lis) / len(lis) >= 0.45):
            for rec, li_el in valid_lis:
                norm_n = rec.company_name.lower()
                if norm_n not in seen_names:
                    seen_names.add(norm_n)
                    records.append(rec)
                    if context_out is not None:
                        context_out.append(li_el)

    return records


def _extract_from_scripts(
    soup: BeautifulSoup,
    source_url: str,
) -> list[ExhibitorRecord]:
    records: list[ExhibitorRecord] = []
    seen_names = set()

    for s in soup.find_all("script"):
        text = s.string or s.get_text()
        if not text:
            continue
        text_clean = text.strip()
        text_lower = text_clean.lower()
        if not (("name" in text_lower or "company" in text_lower or "exhibitor" in text_lower) and (
            "stall" in text_lower or "booth" in text_lower or "stand" in text_lower or "hall" in text_lower
        )):
            continue

        # Strategy 1: Look for JSON structures in script tags (arrays or objects)
        json_candidates = []
        if text_clean.startswith(("[", "{")):
            json_candidates.append(text_clean)

        for m in re.finditer(r"(?:(?:var|let|const)\s+)?([a-zA-Z0-9_$]+)?\s*=\s*(\[\s*\{.*?\}\s*\])\s*(?:;|\n|$)", text, re.DOTALL):
            var_name = (m.group(1) or "").lower()
            if any(ign in var_name for ign in ["segment", "category", "categories", "filter", "dropdown", "taxonomy", "taxonomies", "sector", "industry"]):
                continue
            json_candidates.append(m.group(2))

        for m in re.finditer(r"=\s*(\{\s*[\"'].*?\}\s*)\s*(?:;|\n|$)", text, re.DOTALL):
            json_candidates.append(m.group(1))

        script_extracted = False
        for cand in json_candidates:
            try:
                payload = json.loads(cand)
                api_recs = extract_api_records(payload, source_url)
                if api_recs:
                    for rec in api_recs:
                        if rec.company_name and _is_valid_company_name(rec.company_name):
                            name_key = rec.company_name.lower()
                            if name_key not in seen_names:
                                seen_names.add(name_key)
                                records.append(rec)
                    if records:
                        script_extracted = True
            except Exception:
                pass

        if script_extracted:
            continue

        # Strategy 2: Fallback regex extraction for JS object literals
        obj_pattern = re.compile(r"\{\s*(?:[^{}]+?)\s*\}")
        kv_pattern = re.compile(
            r"""(?:["']?([a-zA-Z0-9_-]+)["']?)\s*:\s*(?:["']([^"']*)["']|([0-9]+(?:\.[0-9]+)?)|null|true|false)"""
        )

        for m in obj_pattern.finditer(text):
            block = m.group(0)
            kvs = {}
            for k, val_quoted, val_num in kv_pattern.findall(block):
                val = val_quoted if val_quoted != "" else val_num
                if val:
                    kvs[k] = val
            if not kvs:
                continue

            rec = normalize_api_record(kvs, source_url)
            if not rec.company_name or not _is_valid_company_name(rec.company_name):
                continue
            name_key = rec.company_name.lower()
            if name_key in seen_names:
                continue
            seen_names.add(name_key)
            records.append(rec)

    return records


def _extract_from_links(
    soup: BeautifulSoup,
    source_url: str,
    base_host: str,
) -> list[ExhibitorRecord]:
    records = []
    keywords = [
        "exhibitor",
        "company",
        "supplier",
        "vendor",
        "manufacturer",
        "profile",
        "member",
        "brand",
        "stand",
        "booth",
    ]

    parsed_source = urlparse(source_url)
    source_path_clean = parsed_source.path.rstrip("/").lower()
    source_host = parsed_source.netloc.lower()

    for link in soup.find_all("a", href=True):
        if _is_inside_global_layout(link):
            continue
        href_raw = link["href"].strip()
        if not href_raw or href_raw.startswith("#"):
            continue
        if href_raw.startswith("javascript:"):
            js_modal_m = re.search(
                r"""(?:openRemoteModal|openModal|showModal|loadModal|viewProfile|showDetail|showExhibitor)\s*\(\s*['"]([^'"]+)['"]""",
                href_raw,
                re.IGNORECASE,
            )
            if js_modal_m:
                href_raw = js_modal_m.group(1).strip()
            else:
                continue

        href_lower = href_raw.lower()
        if any(ign in href_lower for ign in ["cdn-cgi", "email-protection"]):
            continue
        name = link.get_text(" ", strip=True)
        if not _is_valid_company_name(name):
            continue

        detail_url = urljoin(source_url, href_raw)
        parsed_link = urlparse(detail_url)
        link_host = parsed_link.netloc.lower()
        link_path_clean = parsed_link.path.rstrip("/").lower()

        # Skip self-referential links pointing to current directory page
        if link_host == source_host and link_path_clean == source_path_clean:
            continue

        # Skip generic site navigation paths
        if link_path_clean in {
            "", "/", "/exhibitor", "/exhibitors", "/exhibit", "/register",
            "/registration", "/exhibitor-directory", "/exhibitors-directory",
            "/exhibitor-registration", "/visitor-registration",
            "/organizing-company", "/contact-us", "/about-us",
            "/privacy-policy", "/terms-and-conditions",
        }:
            continue

        # Skip form, feedback, enquiry, and document download paths
        if any(nav in link_path_clean for nav in [
            "enquiry", "inquiry", "feedback", "newsletter", "brochure",
            "floor-plan", "floorplan", "guidelines", "manual",
            "exhibitors-profile", "exhibitor-profile", "exhibitors-list", "exhibitor-list",
        ]):
            continue

        # Check if text or link path contains keywords
        text = f"{name} {parsed_link.path}".lower()
        if not any(k in text for k in keywords):
            continue

        is_external = bool(link_host and base_host and link_host != base_host)

        raw_record = ExhibitorRecord(
            company_name=name,
            detail_url=detail_url if not is_external else None,
            website=detail_url if is_external else None,
            source_url=source_url,
            confidence=0.8,
        )
        records.append(normalize_record(raw_record))

    return records


def _extract_html_records_internal(
    html: str,
    source_url: str,
    context_out: list | None = None,
    extraction_method_prefix: str = "HTML",
    pagination_page: Optional[int] = None,
) -> list[ExhibitorRecord]:

    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(source_url).netloc.lower()

    # ------------------------------------------------------------------
    # Strategy 1: Repeated Card / Container Elements
    # ------------------------------------------------------------------
    candidate_containers = []

    # 1a. Semantic articles
    articles = soup.find_all("article")
    if len(articles) >= 2:
        candidate_containers = articles

    # 1b. Common card selectors
    if not candidate_containers:
        for selector in [
            ".exhibitor-card",
            ".exhibitor-item",
            ".ex-card",
            "[class*='exhibitors-list__items__item']",
            "[class*='exhibitor-list__items__item']",
            "[class*='exhibitors-list__item']",
            ".m-exhibitors-list__items__item",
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
            "[class*='ex-card']",
            "[class*='card']",
        ]:
            found = soup.select(selector)
            if len(found) >= 2:
                filtered = []
                for el in found:
                    cls = " ".join(el.get("class", [])).lower()
                    if any(k in cls for k in ["advertising", "billboard", "adbox", "highlight-text", "lightbox"]):
                        continue
                    if _is_inside_global_layout(el):
                        continue
                    filtered.append(el)
                if len(filtered) >= 2:
                    candidate_containers = filtered
                    break

    # 1c. Repeated structural elements from discovery
    LAYOUT_CLASSES = {
        "container", "container-fluid", "row", "col", "wrapper", "header",
        "footer", "nav", "navbar", "sidebar", "menu", "page", "main",
        "dropdown", "dropdown-menu", "dropdown-item", "nav-item",
    }
    CMS_LAYOUT_KEYWORDS = {
        "widget", "column", "container", "wrapper", "section", "elementor",
        "builder", "layout", "header", "footer", "sidebar", "menu", "navbar",
        "banner", "hero", "slider", "carousel", "form", "modal", "popup",
        "dialog", "drawer", "accordion", "tab", "row", "col", "grid",
        "e-con", "site", "wp-block", "content", "inner",
        "description", "desc", "summary", "caption", "text", "bio", "excerpt",
        "contentbox", "eventhead", "leftarea", "rightarea",
        "offcanvas", "off-canvas", "drawer", "teaser", "billboard", "advert",
        "advertising", "advertising-billboard",
    }
    EXHIBITOR_KEYWORDS = {
        "exhibitor", "company", "firm", "participant", "supplier", "vendor",
        "stall", "booth", "stand", "directory", "profile", "member",
    }
    NON_CARD_TAGS = {
        "a", "link", "span", "script", "style", "meta", "br", "hr",
        "input", "button", "option", "i", "b", "strong", "em", "small",
        "label", "ul", "ol", "li", "tbody", "thead", "tfoot", "form",
        "td", "th", "tr", "table", "p", "h1", "h2", "h3", "h4", "h5", "h6",
    }
    FILTER_KEYWORDS = {
        "filter", "filters", "tree-filter", "tree-filters", "facet", "facets",
        "refinement", "refinements", "treeitem", "filter-item", "filteritem",
        "filter-option", "filteroption", "facet-item", "facetitem",
    }
    if not candidate_containers:
        repeated = find_repeated_elements(html, minimum_repetitions=3)
        candidate_options = []
        for rep in repeated:
            sig = rep["signature"]
            parts = sig.split(".")
            tag_name = parts[0].lower()
            classes = set(parts[1:])
            if tag_name in NON_CARD_TAGS:
                continue
            # Skip elements whose class is explicitly a filter / facet control
            if any(any(fk in c.lower() for fk in FILTER_KEYWORDS) for c in classes):
                if not any(res in c.lower() for res in ["result", "filtered", "exhibitor", "company"] for c in classes):
                    continue
            has_exhibitor_class = any(
                any(k in c.lower() for k in EXHIBITOR_KEYWORDS)
                for c in classes
            )
            has_layout_class = any(
                any(k in c.lower() for k in CMS_LAYOUT_KEYWORDS)
                or c in LAYOUT_CLASSES
                or c.startswith(("nav", "dropdown", "elementor", "wp-block", "site-", "o-off-canvas"))
                for c in classes
            )
            if "." in sig:
                try:
                    found = [
                        el for el in soup.find_all(tag_name)
                        if classes.issubset(set(el.get("class", [])))
                    ]
                except Exception:
                    continue
                found = [el for el in found if not _is_inside_global_layout(el)]
                if len(found) >= 3:
                    valid_names_count = 0
                    detail_count = 0
                    booth_count = 0
                    web_count = 0
                    for el in found[:15]:
                        card_rec = _extract_from_card(el, source_url, base_host)
                        if card_rec and card_rec.company_name and _is_valid_company_name(card_rec.company_name):
                            valid_names_count += 1
                        if card_rec and card_rec.detail_url:
                            detail_count += 1
                        if card_rec and card_rec.booth:
                            booth_count += 1
                        if card_rec and card_rec.website:
                            web_count += 1
                    # If it was flagged as layout, but is actually an exhibitor card cluster (e.g. grid items)
                    if has_layout_class and not has_exhibitor_class:
                        has_card_evidence = (
                            valid_names_count >= 2
                            and (booth_count > 0 or detail_count > 0 or web_count > 0)
                        )
                        if not has_card_evidence:
                            # Reject if elements contain large nested lists or tables (it's a column/page wrapper, not an individual card)
                            if any(len(el.find_all("li")) > 5 or len(el.find_all("tr")) > 5 for el in found):
                                continue
                            if valid_names_count == 0 or (detail_count == 0 and booth_count == 0 and web_count == 0):
                                continue
                        else:
                            if any(len(el.find_all("li")) > 30 or len(el.find_all("tr")) > 30 for el in found):
                                continue
                    candidate_options.append({
                        "elements": found,
                        "valid_count": valid_names_count,
                        "detail_count": detail_count,
                        "booth_count": booth_count,
                        "web_count": web_count,
                        "total_count": len(found),
                        "has_exhibitor_class": has_exhibitor_class,
                    })

        if candidate_options:
            candidate_options.sort(
                key=lambda opt: (
                    opt["valid_count"] > 0,
                    opt["booth_count"] > 0,
                    opt["has_exhibitor_class"],
                    opt["detail_count"] > 0 or opt["web_count"] > 0,
                    opt["booth_count"],
                    opt["valid_count"],
                    opt["detail_count"],
                    opt["web_count"],
                    opt["total_count"],
                ),
                reverse=True,
            )
            candidate_containers = candidate_options[0]["elements"]

    # Extract records from discovered containers
    records = []
    if candidate_containers:
        container_ids = {id(c) for c in candidate_containers}
        top_containers = [
            c for c in candidate_containers
            if not any(id(p) in container_ids for p in c.parents)
        ]
        leaf_containers = [
            c for c in candidate_containers
            if not any(id(child) in container_ids for child in c.find_all(recursive=True))
        ]

        # Evaluate top_containers first
        top_recs = []
        top_provs = []
        for idx, card in enumerate(top_containers):
            rec = _extract_from_card(card, source_url, base_host)
            if rec:
                top_recs.append(rec)
                if context_out is not None:
                    top_provs.append(_build_dom_provenance(
                        card, source_url, f"{extraction_method_prefix}_CARD",
                        card_index=idx, pagination_page=pagination_page,
                    ))

        # If an outer container wrapped multiple candidate cards (common in CSS grid/Bootstrap/CMS layouts),
        # top_containers will contain only the outer wrapper(s) and yield very few records, while leaf_containers
        # contains the true individual items. We evaluate leaf_containers when they form a distinct item cluster.
        if len(leaf_containers) > len(top_containers) and len(leaf_containers) >= 3:
            leaf_recs = []
            leaf_provs = []
            for idx, card in enumerate(leaf_containers):
                rec = _extract_from_card(card, source_url, base_host)
                if rec:
                    leaf_recs.append(rec)
                    if context_out is not None:
                        leaf_provs.append(_build_dom_provenance(
                            card, source_url, f"{extraction_method_prefix}_CARD",
                            card_index=idx, pagination_page=pagination_page,
                        ))
            if len(leaf_recs) > len(top_recs):
                records = leaf_recs
                if context_out is not None:
                    context_out[:] = leaf_provs
            else:
                records = top_recs
                if context_out is not None:
                    context_out[:] = top_provs
        else:
            records = top_recs
            if context_out is not None:
                context_out[:] = top_provs

    # ------------------------------------------------------------------
    # Strategy 2: Directory Table Extraction
    # ------------------------------------------------------------------
    table_raw_ctx = [] if context_out is not None else None
    table_recs = _extract_from_tables(soup, source_url, exclude_containers=candidate_containers, context_out=table_raw_ctx)
    if table_recs:
        if not records or len(table_recs) > len(records):
            records = table_recs
            if context_out is not None and table_raw_ctx is not None:
                context_out[:] = [
                    _build_dom_provenance(
                        row_el, source_url, f"{extraction_method_prefix}_TABLE",
                        table_headers=hdrs, row_index=r_idx, pagination_page=pagination_page,
                    )
                    for row_el, hdrs, r_idx in table_raw_ctx
                ]

    # ------------------------------------------------------------------
    # Strategy 2b: Directory List Extraction (ul / ol lists of exhibitors)
    # ------------------------------------------------------------------
    list_raw_ctx = [] if context_out is not None else None
    list_recs = _extract_from_lists(soup, source_url, base_host, context_out=list_raw_ctx)
    if list_recs:
        if not records or len(list_recs) > len(records):
            records = list_recs
            if context_out is not None and list_raw_ctx is not None:
                context_out[:] = [
                    _build_dom_provenance(
                        li_el, source_url, f"{extraction_method_prefix}_LIST",
                        card_index=idx, pagination_page=pagination_page,
                    )
                    for idx, li_el in enumerate(list_raw_ctx)
                ]
        else:
            existing_names = {r.company_name.lower() for r in records if r.company_name}
            for idx, lr in enumerate(list_recs):
                if lr.company_name and lr.company_name.lower() not in existing_names:
                    records.append(lr)
                    existing_names.add(lr.company_name.lower())
                    if context_out is not None and list_raw_ctx is not None and idx < len(list_raw_ctx):
                        context_out.append(_build_dom_provenance(
                            list_raw_ctx[idx], source_url, f"{extraction_method_prefix}_LIST",
                            card_index=idx, pagination_page=pagination_page,
                        ))

    # ------------------------------------------------------------------
    # Strategy 3: Inline Script Dataset Extraction
    # ------------------------------------------------------------------
    script_recs = _extract_from_scripts(soup, source_url)
    if script_recs:
        if not records or len(script_recs) > len(records):
            records = script_recs
            if context_out is not None:
                context_out[:] = [
                    _build_dom_provenance(None, source_url, f"{extraction_method_prefix}_SCRIPT", pagination_page=pagination_page)
                    for _ in script_recs
                ]

    # ------------------------------------------------------------------
    # Strategy 4: Fallback to Link-Based Extraction
    # ------------------------------------------------------------------
    if not records:
        records = _extract_from_links(soup, source_url, base_host)
        if context_out is not None:
            context_out[:] = [
                _build_dom_provenance(None, source_url, f"{extraction_method_prefix}_LINK", pagination_page=pagination_page)
                for _ in records
            ]

    return records


def _find_nearest_heading(el) -> Optional[str]:
    """Walk up at most 3 levels to find a section-scoped heading without grabbing global hero h1."""
    curr = el
    for _ in range(3):
        if not curr or curr.name in ("body", "html", "[document]"):
            break
        # Check immediate preceding heading sibling
        prev = curr.find_previous_sibling(["h1", "h2", "h3", "h4"])
        if prev and prev.get_text(" ", strip=True):
            return prev.get_text(" ", strip=True)[:150]
        parent = curr.parent
        if parent and parent.name not in ("body", "html", "[document]"):
            # Check direct child heading of parent section
            for child in parent.find_all(["h1", "h2", "h3", "h4"], recursive=False):
                txt = child.get_text(" ", strip=True)
                if txt:
                    return txt[:150]
        curr = parent
    return None


def _build_dom_provenance(
    el: Any,
    source_url: str,
    extraction_method: str,
    table_headers: Optional[list[str]] = None,
    row_index: Optional[int] = None,
    card_index: Optional[int] = None,
    pagination_page: Optional[int] = None,
):
    from app.core.contracts import CandidateProvenance

    if el is None:
        return CandidateProvenance(
            source_url=source_url,
            extraction_method=extraction_method,
            pagination_page=pagination_page,
        )

    c_tag = getattr(el, "name", None)
    c_classes = [str(c) for c in (el.get("class") or []) if c]
    anc_classes: list[str] = []
    anc_ids: list[str] = []
    for depth, p in enumerate(el.parents):
        if depth >= 5 or not getattr(p, "name", None) or p.name in ("body", "html", "[document]"):
            break
        for cls in (p.get("class") or []):
            if cls and str(cls) not in anc_classes:
                anc_classes.append(str(cls))
        pid = p.get("id")
        if pid and str(pid) not in anc_ids:
            anc_ids.append(str(pid))

    return CandidateProvenance(
        source_url=source_url,
        extraction_method=extraction_method,
        container_tag=c_tag,
        container_classes=c_classes,
        ancestor_classes=anc_classes,
        ancestor_ids=anc_ids,
        nearest_heading=_find_nearest_heading(el),
        surrounding_text=el.get_text(" ", strip=True),
        table_headers=list(table_headers or []),
        row_index=row_index,
        card_index=card_index,
        pagination_page=pagination_page,
    )


def extract_html_records_with_context(
    html: str,
    source_url: str,
    extraction_method_prefix: str = "HTML",
    pagination_page: Optional[int] = None,
) -> tuple[list[ExhibitorRecord], list]:
    """
    Context-aware HTML extraction returning (records, CandidateProvenance list)
    aligned 1:1 while preserving extract_html_records() public signature unchanged.
    """
    from app.core.contracts import CandidateProvenance

    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(source_url).netloc.lower()

    # Run internal extraction via public extract_html_records first? No, run _extract_html_records_internal
    # with context tracking on soup elements.
    prov_items: list[tuple[ExhibitorRecord, CandidateProvenance]] = []

    # Re-use _extract_html_records_internal for strategy selection, capturing provenance
    records_ctx: list = []
    recs = _extract_html_records_internal(
        html=html,
        source_url=source_url,
        context_out=records_ctx,
        extraction_method_prefix=extraction_method_prefix,
        pagination_page=pagination_page,
    )
    if records_ctx and len(records_ctx) == len(recs):
        return recs, records_ctx

    # Fallback: build default provenance when script/link/adapter fallback ran
    default_provs = [
        CandidateProvenance(
            source_url=source_url,
            extraction_method=f"{extraction_method_prefix}_FALLBACK",
            pagination_page=pagination_page,
        )
        for _ in recs
    ]
    return recs, default_provs


def extract_html_records(
    html: str,
    source_url: str,
) -> list[ExhibitorRecord]:
    """
    Public entry point for HTML exhibitor record extraction.
    Acts as a deterministic, non-recursive backend router based on SCRAPER_HTML_BACKEND.
    Defaults to 'legacy' (BeautifulSoup).
    """
    from app.extraction.adapters.factory import HTMLExtractorFactory

    adapter = HTMLExtractorFactory.create()
    return adapter.extract(html=html, source_url=source_url)
