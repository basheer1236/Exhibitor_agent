"""
Deterministic Entity & Event-Role Classifier for Universal Exhibitor Scraper.

Implements multi-factor evidence corroboration without LLM or external AI dependencies:
- Disaggregates EntityType (COMPANY, PERSON, ORGANIZATION, etc.) from EventRole (EXHIBITOR, SPONSOR, etc.).
- Evaluates DOM container ancestry, semantic keywords, heading tags, and surrounding layout clues.
- Applies corporate name linguistic validation vs personal name patterns vs navigation labels.
- Calculates an explainable confidence score and assigns a concrete classification outcome.
"""

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any, Dict, List, Optional, Set, Tuple


class EntityType(str, Enum):
    COMPANY = "COMPANY"
    PERSON = "PERSON"
    ORGANIZATION = "ORGANIZATION"
    PRODUCT = "PRODUCT"
    EVENT = "EVENT"
    CATEGORY = "CATEGORY"
    UNKNOWN = "UNKNOWN"


class EventRole(str, Enum):
    EXHIBITOR = "EXHIBITOR"
    SPONSOR = "SPONSOR"
    ORGANIZER = "ORGANIZER"
    MEDIA_PARTNER = "MEDIA_PARTNER"
    INDUSTRY_PARTNER = "INDUSTRY_PARTNER"
    SPEAKER = "SPEAKER"
    ADVERTISEMENT = "ADVERTISEMENT"
    NAVIGATION = "NAVIGATION"
    UNKNOWN = "UNKNOWN"


class ExhibitorClassification(str, Enum):
    VERIFIED_EXHIBITOR = "VERIFIED_EXHIBITOR"
    LIKELY_EXHIBITOR = "LIKELY_EXHIBITOR"
    UNVERIFIED_COMPANY = "UNVERIFIED_COMPANY"
    SPONSOR = "SPONSOR"
    SPEAKER = "SPEAKER"
    ORGANIZER = "ORGANIZER"
    MEDIA_PARTNER = "MEDIA_PARTNER"
    INDUSTRY_PARTNER = "INDUSTRY_PARTNER"
    ADVERTISEMENT = "ADVERTISEMENT"
    NAVIGATION_ELEMENT = "NAVIGATION_ELEMENT"
    PAGE_METADATA = "PAGE_METADATA"
    DUPLICATE = "DUPLICATE"
    INVALID_RECORD = "INVALID_RECORD"
    UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# Linguistic & Keyword Lexicons (Deterministic Heuristics)
# ---------------------------------------------------------------------------

CORPORATE_LEGAL_SUFFIXES = (
    "ltd", "ltd.", "limited", "pvt ltd", "pvt. ltd.", "pvt. ltd", "pvt.ltd", "pvt.ltd.",
    "private limited", "inc", "inc.", "corp", "corp.", "corporation", "co.", "co", "company",
    "co.ltd", "co.ltd.", "co.,ltd.", "llc", "llc.", "llp", "llp.", "gmbh", "gmbh.",
    "s.a.", "sa", "b.v.", "bv", "s.p.a.", "spa", "ag", "nv", "kg", "s.r.o.", "sirketi",
    "srl", "s.r.l.", "pty ltd", "pty. ltd.", "plc", "plc.", "holding", "holdings",
    "technologies", "technology", "solutions", "industries", "systems", "enterprises",
    "international", "group", "engineering", "instruments", "energy", "solar",
    "chemicals", "pharma", "pharmaceuticals", "materials", "robotics", "automation",
    "manufacturing", "laboratories", "labs", "power", "networks", "logistics",
)

PERSONAL_HONORIFICS = (
    "mr", "mr.", "mrs", "mrs.", "ms", "ms.", "dr", "dr.", "prof", "prof.",
    "he mr", "h.e.", "shri", "smt", "adv", "er.", "hon.", "capt.",
)

# Commercial / industrial nouns frequently appearing in honorific-prefixed business names
# (e.g., "Shri Balaji Silver Metal", "Shri Ganesh Hardware & Doors") without a legal suffix.
BUSINESS_TRADE_NOUNS = frozenset({
    "metal", "metals", "silver", "gold", "steel", "iron", "alloy", "alloys",
    "aluminium", "aluminum", "copper", "brass", "hardware", "door", "doors",
    "window", "windows", "glass", "glazing", "plastic", "plastics", "polymer",
    "polymers", "extrusion", "profiles", "machinery", "machine", "machines",
    "tool", "tools", "trader", "traders", "trading", "export", "exports",
    "import", "imports", "impex", "fabric", "fabrics", "textile", "textiles",
    "packaging", "ceramic", "ceramics", "granite", "marble", "cable", "cables",
    "wire", "wires", "pipe", "pipes", "fittings", "furniture", "decor",
    "product", "products", "associates", "builders", "developers", "agency",
    "agencies", "works", "mill", "mills", "foundry", "forging", "forgings",
    "casting", "castings", "component", "components", "electrical", "electricals",
    "electronics", "electro", "chem", "chemicals", "pharma", "foods", "agro",
    "rubber", "paper", "printing", "pack", "coats", "coatings", "paints",
    "valves", "pumps", "motors", "bearings", "fasteners", "plywood", "timber",
    "laminates", "veneers", "tiles", "sanitary", "sanitaryware", "tiles",
})

PERSONAL_ROLE_KEYWORDS = (
    "speaker", "keynote", "panelist", "moderator", "chief executive", "director",
    "managing director", "ceo", "cto", "cfo", "vp", "president", "founder", "chairman",
    "co-founder", "minister", "ambassador", "secretary", "dignitary", "guest of honour",
)

EXPLICIT_SPONSOR_PHRASES = (
    "sponsor", "sponsors", "sponsorship", "supported by", "powered by", "presented by",
    "associate sponsor", "principal sponsor", "platinum sponsor", "gold sponsor",
    "silver sponsor", "bronze sponsor", "diamond sponsor", "title sponsor", "co-sponsor",
    "lanyard sponsor", "badge sponsor", "registration partner", "hospitality partner",
    "vip lounge", "zone partner",
)

SPONSOR_TIER_WORDS = frozenset({"platinum", "gold", "silver", "bronze", "diamond"})


def _contains_keyword_boundary(text: str, keywords: tuple[str, ...]) -> bool:
    for kw in keywords:
        if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", text):
            return True
    return False

ORGANIZER_KEYWORDS = (
    "organised by", "organized by", "event organizer", "event organiser", "venue",
    "managed by", "in association with", "hosted by", "co-organised by", "co-organized by",
)

PARTNER_KEYWORDS = (
    "media partner", "media partners", "supporting association", "partner association",
    "institutional partner", "knowledge partner", "industry partner", "official partner",
    "supporting partner", "association partner", "trade association", "chamber of commerce",
)

AD_PROMO_KEYWORDS = (
    "book your stand", "book your space", "book a stand", "reserve your stand",
    "why exhibit", "why visit", "exhibit now", "register now", "download brochure",
    "banner", "billboard", "advert", "advertisement", "promo", "stand contractor",
)

NAV_KEYWORDS = (
    "home", "about us", "contact us", "faq", "faqs", "frequently asked questions",
    "floor plan", "venue map", "agenda", "conference", "schedule", "privacy policy",
    "terms of use", "cookies policy", "quick links", "site map", "sitemap", "login",
)

UI_BADGE_LABELS = frozenset({
    "featured", "featured exhibitor", "featured exhibitors", "featured sponsor",
    "featured sponsors", "new", "new exhibitor", "sponsored", "sponsor",
    "platinum", "gold", "silver", "bronze", "exhibitor", "exhibitors",
    "view all", "see all", "learn more", "read more", "show more", "load more",
    "filter", "filters", "all categories", "all exhibitors", "reset filters",
    "popular", "recommended", "highlights", "found",
})

EVENT_KEYWORDS = (
    "expo", "exposition", "summit", "conference", "symposium", "conclave", "forum",
    "trade show", "tradeshow", "fair", "congress", "seminar", "convention", "colocated",
    "exhibitors and participants", "participants list", "exhibitor directory", "zone",
)


@dataclass
class CandidateEvidence:
    """Detailed structural and contextual evidence collected for a candidate."""
    raw_name: str
    cleaned_name: str
    source_url: str
    container_tag: Optional[str] = None
    container_classes: List[str] = field(default_factory=list)
    ancestor_classes: List[str] = field(default_factory=list)
    ancestor_ids: List[str] = field(default_factory=list)
    has_booth: bool = False
    booth_value: Optional[str] = None
    has_hall: bool = False
    hall_value: Optional[str] = None
    has_website: bool = False
    website_value: Optional[str] = None
    has_detail_url: bool = False
    detail_url_value: Optional[str] = None
    has_category: bool = False
    category_values: List[str] = field(default_factory=list)
    in_table_row: bool = False
    has_logo: bool = False
    is_verified_api: bool = False
    points_awarded: Dict[str, float] = field(default_factory=dict)
    penalties_applied: Dict[str, float] = field(default_factory=dict)


@dataclass
class ClassificationResult:
    """Deterministic classification decision and explainable score."""
    entity_type: EntityType
    event_role: EventRole
    classification: ExhibitorClassification
    confidence: float
    is_genuine_exhibitor: bool
    evidence: CandidateEvidence
    reasons: List[str] = field(default_factory=list)
    action: str = "KEEP"  # "KEEP", "REVIEW", "REJECT"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entity_type": self.entity_type.value,
            "event_role": self.event_role.value,
            "classification": self.classification.value,
            "confidence": round(self.confidence, 3),
            "is_genuine_exhibitor": self.is_genuine_exhibitor,
            "action": self.action,
            "reasons": self.reasons,
            "has_booth": self.evidence.has_booth,
            "has_hall": self.evidence.has_hall,
            "has_website": self.evidence.has_website,
            "has_detail_url": self.evidence.has_detail_url,
        }


# ---------------------------------------------------------------------------
# Deterministic Classification Rules
# ---------------------------------------------------------------------------

def _has_corporate_suffix(name_lower: str) -> bool:
    """Match corporate legal suffixes at word boundaries so e.g. 'usa' never matches 'sa'."""
    for suffix in CORPORATE_LEGAL_SUFFIXES:
        if re.search(rf"(?:^|[\s,/&]){re.escape(suffix)}(?:$|[\s,])", name_lower):
            return True
    return False


_REGION_OR_COUNTRY_LABELS = {
    "usa", "u.s.a.", "us", "united states", "united states of america",
    "uk", "u.k.", "united kingdom", "europe", "rest of world", "row",
    "asia", "africa", "north america", "south america", "latin america",
    "middle east", "oceania", "apac", "emea", "americas", "global", "worldwide",
    "canada", "germany", "france", "india", "china", "japan", "brazil", "australia",
}


def classify_exhibitor_candidate(
    name: str,
    source_url: str,
    booth: Optional[str] = None,
    hall: Optional[str] = None,
    website: Optional[str] = None,
    detail_url: Optional[str] = None,
    category: Optional[List[str]] = None,
    container_classes: Optional[List[str]] = None,
    ancestor_classes: Optional[List[str]] = None,
    ancestor_ids: Optional[List[str]] = None,
    container_tag: Optional[str] = None,
    surrounding_text: Optional[str] = None,
    is_verified_api: bool = False,
) -> ClassificationResult:
    """
    Evaluates candidate information across multi-factor deterministic rules.
    Decouples EntityType from EventRole and computes an explainable confidence score.
    """
    clean_name = " ".join((name or "").strip().split())
    name_lower = clean_name.lower()
    container_classes = container_classes or []
    ancestor_classes = ancestor_classes or []
    ancestor_ids = ancestor_ids or []
    category_list = category or []
    surrounding = (surrounding_text or "").lower()

    # Aggregate classes and IDs for ancestry context
    all_context_tokens = set()
    for cls in container_classes + ancestor_classes:
        for token in re.split(r"[-_ ]+", cls.lower()):
            if token:
                all_context_tokens.add(token)
    for id_val in ancestor_ids:
        for token in re.split(r"[-_ ]+", id_val.lower()):
            if token:
                all_context_tokens.add(token)

    evidence = CandidateEvidence(
        raw_name=name,
        cleaned_name=clean_name,
        source_url=source_url,
        container_tag=container_tag,
        container_classes=list(container_classes),
        ancestor_classes=list(ancestor_classes),
        ancestor_ids=list(ancestor_ids),
        has_booth=bool(booth and str(booth).strip() and str(booth).strip() not in {"-", "N/A", "none"}),
        booth_value=str(booth).strip() if booth else None,
        has_hall=bool(hall and str(hall).strip() and str(hall).strip() not in {"-", "N/A", "none"}),
        hall_value=str(hall).strip() if hall else None,
        has_website=bool(website and str(website).strip().startswith(("http://", "https://"))),
        website_value=str(website).strip() if website else None,
        has_detail_url=bool(detail_url and str(detail_url).strip().startswith(("http://", "https://"))),
        detail_url_value=str(detail_url).strip() if detail_url else None,
        has_category=bool(category_list and len(category_list) > 0),
        category_values=category_list,
        in_table_row=(container_tag == "tr" or "tr" in (container_tag or "")),
        is_verified_api=bool(is_verified_api),
    )

    reasons: List[str] = []
    points: float = 0.0
    penalties: float = 0.0

    # -----------------------------------------------------------------------
    # 1. Structural Invalidation (Immediate Rejections)
    # -----------------------------------------------------------------------
    if not clean_name or len(clean_name) < 2:
        return ClassificationResult(
            entity_type=EntityType.UNKNOWN,
            event_role=EventRole.UNKNOWN,
            classification=ExhibitorClassification.INVALID_RECORD,
            confidence=0.0,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=["Empty or single-character name string"],
        )

    # Single lowercase word without corporate legal suffix or directory evidence (raw image file slugs like "globus")
    has_corp_suffix = _has_corporate_suffix(name_lower)
    if clean_name.islower() and " " not in clean_name and not has_corp_suffix and not evidence.has_booth and not evidence.has_website and not evidence.in_table_row:
        return ClassificationResult(
            entity_type=EntityType.UNKNOWN,
            event_role=EventRole.UNKNOWN,
            classification=ExhibitorClassification.INVALID_RECORD,
            confidence=0.0,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Single uncapitalized word slug without corporate structure or directory evidence: '{clean_name}'"],
        )

    # Standalone UI badge / section heading / CTA labels without exhibitor evidence
    if (
        name_lower in UI_BADGE_LABELS
        and not evidence.has_booth
        and not evidence.has_website
        and not evidence.has_detail_url
        and not evidence.in_table_row
        and not has_corp_suffix
        and not evidence.is_verified_api
    ):
        return ClassificationResult(
            entity_type=EntityType.UNKNOWN,
            event_role=EventRole.NAVIGATION,
            classification=ExhibitorClassification.NAVIGATION_ELEMENT,
            confidence=0.0,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Standalone UI badge or section label without exhibitor evidence: '{clean_name}'"],
        )

    # -----------------------------------------------------------------------
    # 2. Context Ancestry Check (Negative Filters)
    # -----------------------------------------------------------------------
    # 2a. Navigation / FAQ / Legal metadata
    is_nav_element = any(k in name_lower for k in NAV_KEYWORDS) or any(
        k in all_context_tokens for k in ["nav", "navbar", "menu", "header", "footer", "breadcrumb", "faq", "accordion"]
    )
    if is_nav_element and not evidence.has_booth and not evidence.in_table_row:
        # Check if the name itself is literally a navigation or FAQ heading
        if any(nav_phrase in name_lower for nav_phrase in [
            "frequently asked", "how can i", "why should i", "join our mailing",
            "terms of use", "privacy policy", "contact us", "quick links", "testimonials",
            "floor plan", "exhibitor list 202", "opening times", "register as",
            "exhibitors 20", "previous exhibitors", "past exhibitors", "featured exhibitors",
        ]) or re.search(r"^(?:our\s+|all\s+|key\s+|featured\s+|previous\s+|past\s+|confirmed\s+)?exhibitors?(?:\s+(?:&|and)\s+(?:partners?|sponsors?))?(?:\s+20\d\d)?$", name_lower):
            return ClassificationResult(
                entity_type=EntityType.CATEGORY if "faq" in name_lower else EntityType.UNKNOWN,
                event_role=EventRole.NAVIGATION,
                classification=ExhibitorClassification.NAVIGATION_ELEMENT,
                confidence=0.05,
                is_genuine_exhibitor=False,
                action="REJECT",
                evidence=evidence,
                reasons=[f"Matches navigation/FAQ text pattern: '{clean_name}'"],
            )

    # 2b. Speaker / Person detection
    has_corp_syntax = _has_corporate_suffix(name_lower)
    name_words_alpha = {w.strip(".,&()-") for w in name_lower.split()}
    has_business_trade_noun = bool(name_words_alpha & BUSINESS_TRADE_NOUNS)
    has_honorific = any(name_lower.startswith(h + " ") for h in PERSONAL_HONORIFICS)
    has_speaker_container = any(
        k in all_context_tokens for k in ["speaker", "speakers", "keynote", "faculty", "panelist"]
    )
    is_speaker_role = _contains_keyword_boundary(surrounding, PERSONAL_ROLE_KEYWORDS)
    is_business_with_honorific = has_honorific and (
        has_corp_syntax
        or has_business_trade_noun
        or (
            not has_speaker_container
            and not is_speaker_role
            and (evidence.has_detail_url or evidence.has_website or evidence.in_table_row)
            and any(k in all_context_tokens for k in ["exhibitor", "exhibitors", "directory", "participant", "catalogue", "catalog"])
        )
    )
    effective_honorific = has_honorific and not is_business_with_honorific
    if (effective_honorific or has_speaker_container or (is_speaker_role and not has_corp_syntax and not (evidence.in_table_row and evidence.has_detail_url))) and not evidence.has_booth and not any(name_lower.endswith(s) for s in CORPORATE_LEGAL_SUFFIXES):
        return ClassificationResult(
            entity_type=EntityType.PERSON,
            event_role=EventRole.SPEAKER,
            classification=ExhibitorClassification.SPEAKER,
            confidence=0.1,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Identified as conference speaker or dignitary: '{clean_name}'"],
        )

    # 2c. Sponsor / Partner detection
    has_sponsor_container = any(
        k in all_context_tokens for k in ["sponsor", "sponsors", "sponsorship", "supported-by", "partner", "partners", "carousel", "brands-slider"]
    )
    has_explicit_sponsor_phrase = _contains_keyword_boundary(surrounding, EXPLICIT_SPONSOR_PHRASES)
    is_standalone_tier_label = name_lower in SPONSOR_TIER_WORDS
    is_sponsor_context = (
        has_sponsor_container
        or is_standalone_tier_label
        or (has_explicit_sponsor_phrase and not (has_corp_syntax and evidence.in_table_row and evidence.has_detail_url))
    )

    is_organizer_context = any(
        k in all_context_tokens for k in ["organizer", "organiser", "hosted-by", "association"]
    ) or any(k in surrounding for k in ORGANIZER_KEYWORDS)

    # 2d. Advertisement / Booth Booking CTA
    if any(k in name_lower for k in ["book your space", "book your stand", "why exhibit", "download brochure", "exhibit in 20"]):
        return ClassificationResult(
            entity_type=EntityType.EVENT,
            event_role=EventRole.ADVERTISEMENT,
            classification=ExhibitorClassification.ADVERTISEMENT,
            confidence=0.0,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Identified as event marketing or booth booking CTA banner: '{clean_name}'"],
        )

    # 2e. Co-located Event / Sub-expo / Zone Heading detection
    has_corp_suffix = _has_corporate_suffix(name_lower)
    is_zone_or_hall_label = bool(
        re.fullmatch(r"(?:zone|hall|pavilion|sector|block|floor)\s*[-:]?\s*(?:\d+[a-z]?|[a-z])", name_lower)
    )
    if is_zone_or_hall_label and not evidence.has_booth and not has_corp_suffix and not evidence.has_website and not evidence.has_detail_url:
        return ClassificationResult(
            entity_type=EntityType.CATEGORY,
            event_role=EventRole.NAVIGATION,
            classification=ExhibitorClassification.PAGE_METADATA,
            confidence=0.05,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Identified as hall or zone section label: '{clean_name}'"],
        )

    explicit_banner_classes = " ".join(c.lower() for c in (container_classes + ancestor_classes))
    has_colocated_banner_context = (
        any(k in all_context_tokens for k in ["colocated", "co-located"])
        or any(b in explicit_banner_classes for b in ["event-banner", "sub-expo", "concurrent-event", "colocated-expo"])
    )
    has_event_word_in_name = any(
        k in name_lower.split() for k in ["expo", "summit", "conference", "conclave", "symposium", "exposition", "tradeshow"]
    )
    if (
        (has_event_word_in_name or (has_colocated_banner_context and not evidence.has_detail_url and not evidence.has_website))
        and not evidence.has_booth
        and not has_corp_suffix
    ):
        return ClassificationResult(
            entity_type=EntityType.EVENT,
            event_role=EventRole.NAVIGATION,
            classification=ExhibitorClassification.PAGE_METADATA,
            confidence=0.1,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Identified as co-located event, expo, or conference banner: '{clean_name}'"],
        )

    # 2f. Administrative / Geo-location / Privacy-jurisdiction labels (e.g. USA, Europe, Rest of World, DUAA exemptions)
    is_geo_division = (
        any(name_lower.startswith(p) for p in ["kabupaten ", "kota ", "district ", "province ", "state of ", "city of "])
        or name_lower in _REGION_OR_COUNTRY_LABELS
        or any(term in name_lower for term in ["duaa exemption", "cookie consent", "privacy preference", "gdpr", "ccpa"])
    )
    if is_geo_division and not evidence.has_booth and not evidence.has_website and not evidence.has_detail_url and not has_corp_suffix:
        return ClassificationResult(
            entity_type=EntityType.CATEGORY,
            event_role=EventRole.NAVIGATION,
            classification=ExhibitorClassification.PAGE_METADATA,
            confidence=0.05,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Identified as administrative division or city/region label: '{clean_name}'"],
        )

    # 2g. Product Category / Industry Segment detection (e.g. 'Agrochemicals & Intermediates', 'Machinery Related To Technical Textiles')
    strict_legal_entity = any(
        name_lower.endswith(s) or f" {s} " in name_lower
        for s in [
            "ltd", "ltd.", "limited", "pvt ltd", "pvt. ltd.", "pvt.ltd", "pvt.ltd.",
            "private limited", "inc", "inc.", "corp", "corp.", "corporation",
            "llc", "llc.", "llp", "llp.", "gmbh", "plc", "s.a.", "b.v.",
            "s.p.a.", "spa", "ag", "nv", "co.ltd", "co.,ltd.",
        ]
    )
    name_word_count = len(clean_name.split())
    is_product_category = (
        name_lower in {
            "agrochemicals & intermediates", "chemical technologies", "consultancy services",
            "contract manufacturing", "contract manufacturing, custom synthesis and research",
            "custom synthesis and research", "data services",
            "dyes, pigments, textile chemicals", "financial & insurance services", "fine chemicals",
            "flavours, fragrances, aroma chemicals", "home & personal care ingredients",
            "industry association", "oil & gas", "organic and inorganic chemicals",
            "paint, coating, inks", "pharmaceuticals (apis, intermediates)",
            "plastics additives", "speciality chemicals", "water treatment chemicals",
            "technical textile products", "laboratory testing and measuring equipment",
        }
        or (
            any(name_lower.endswith(s) for s in [" chemicals", " ingredients", " additives", " intermediates"])
            and (" & " in clean_name or ", " in clean_name)
        )
        or any(
            name_lower.startswith(p)
            for p in (
                "machinery of ", "machinery for ", "machinery related to ",
                "equipment for ", "equipment and product ", "software for ",
                "dyestuffs and chemical products ", "technical information services",
                "natural fibres,", "erp pacakge", "erp package",
                "transportation, material handling", "washing, bleaching, dyeing",
                "printing & digital printing", "garment making machinery",
                "made-up machinery", "knitting/ hosiery machinery", "embroidery machinery",
            )
        )
        or any(
            name_lower.endswith(s)
            for s in (
                "machinery and accessories", "measuring equipment",
                "packing equipment", "plant operations",
                "institutes & coes", "and accessories",
            )
        )
        or (
            name_word_count >= 7
            and ("," in clean_name or "/" in clean_name or "(" in clean_name)
            and any(
                w in name_lower
                for w in (
                    "machinery", "equipment", "accessories", "fibres", "yarns",
                    "monitoring", "processing", "prevention", "institutes",
                )
            )
        )
    )
    if is_product_category and not evidence.has_booth and not evidence.has_website and not evidence.has_detail_url and not strict_legal_entity and not evidence.in_table_row:
        return ClassificationResult(
            entity_type=EntityType.CATEGORY,
            event_role=EventRole.NAVIGATION,
            classification=ExhibitorClassification.PAGE_METADATA,
            confidence=0.05,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=[f"Identified as product category or industry sector filter: '{clean_name}'"],
        )

    # -----------------------------------------------------------------------
    # 3. Positive Evidence Corroboration Scoring
    # -----------------------------------------------------------------------
    # Layer 1: Booth / Hall presence (Highest deterministic corroboration)
    if evidence.has_booth:
        points += 55.0
        evidence.points_awarded["booth_present"] = 55.0
        reasons.append(f"Verified booth allocated: '{evidence.booth_value}'")

    if evidence.has_hall:
        points += 15.0
        evidence.points_awarded["hall_present"] = 15.0
        reasons.append(f"Verified hall location: '{evidence.hall_value}'")

    # Layer 2: Dedicated directory table, verified API, or detail page
    if evidence.in_table_row:
        points += 20.0
        evidence.points_awarded["directory_table_row"] = 20.0
        reasons.append("Structured in directory table row")

    if evidence.is_verified_api:
        points += 45.0
        evidence.points_awarded["verified_api_collection"] = 45.0
        reasons.append("Corroborated by verified exhibitor API collection")

    if evidence.has_detail_url:
        points += 15.0
        evidence.points_awarded["exhibitor_detail_url"] = 15.0
        reasons.append("Contains dedicated exhibitor profile link")

    if evidence.has_website:
        points += 10.0
        evidence.points_awarded["company_website"] = 10.0
        reasons.append("Contains official company website")

    if evidence.has_category:
        points += 10.0
        evidence.points_awarded["product_category"] = 10.0
        reasons.append(f"Classified under {len(evidence.category_values)} product sector(s)")

    # Layer 3: Corporate Name Syntax
    has_corp_suffix = _has_corporate_suffix(name_lower)
    is_capitalized_multi_word = False
    if has_corp_suffix:
        points += 15.0
        evidence.points_awarded["corporate_legal_suffix"] = 15.0
        reasons.append("Name contains recognized corporate legal suffix")
    else:
        # Multi-word business capitalization check
        words = clean_name.split()
        if len(words) >= 2 and all(w[0].isupper() or w.isupper() for w in words if w.isalpha()):
            is_capitalized_multi_word = True
            points += 5.0
            evidence.points_awarded["capitalized_business_name"] = 5.0

    # Layer 4: Directory Container Context
    is_directory_context = any(
        k in all_context_tokens for k in ["exhibitor", "exhibitors", "directory", "participant", "participants", "catalogue", "catalog", "stand"]
    )
    if is_directory_context:
        points += 15.0
        evidence.points_awarded["directory_container_context"] = 15.0
        reasons.append("Enclosed within designated exhibitor directory container")

    # Layer 5: Corroborated Exhibitor Evidence for Boothless / Hall-less Directories
    if (
        not evidence.has_booth
        and not evidence.has_hall
        and not is_sponsor_context
        and not is_organizer_context
        and not is_nav_element
        and is_directory_context
        and (evidence.has_website or evidence.has_detail_url)
        and (
            has_corp_suffix
            or is_capitalized_multi_word
            or has_business_trade_noun
            or evidence.has_category
            or evidence.in_table_row
            or (evidence.has_website and evidence.has_detail_url)
        )
    ):
        points += 15.0
        evidence.points_awarded["boothless_directory_corroboration"] = 15.0
        reasons.append("Corroborated exhibitor entry (directory container + company link/profile)")

    # Layer 6: Hall-Allocated Exhibitor Corroboration in Boothless Directories
    if (
        not evidence.has_booth
        and evidence.has_hall
        and not is_sponsor_context
        and not is_organizer_context
        and not is_nav_element
        and is_directory_context
        and (has_corp_suffix or is_capitalized_multi_word or has_business_trade_noun or not clean_name.islower())
    ):
        points += 15.0
        evidence.points_awarded["hall_directory_corroboration"] = 15.0
        reasons.append("Corroborated hall-allocated exhibitor inside directory container")

    # -----------------------------------------------------------------------
    # 4. Penalty Application (Context Collisions)
    # -----------------------------------------------------------------------
    if is_sponsor_context and not evidence.has_booth and not evidence.in_table_row:
        penalties += 40.0
        evidence.penalties_applied["isolated_sponsor_carousel"] = 40.0
        reasons.append("Detected in sponsor/partner carousel without booth allocation")

    if is_organizer_context and not evidence.has_booth:
        penalties += 40.0
        evidence.penalties_applied["organizer_context"] = 40.0
        reasons.append("Detected in event organizer context")

    # -----------------------------------------------------------------------
    # 5. Entity Type & Event Role Resolution
    # -----------------------------------------------------------------------
    entity_type = EntityType.COMPANY
    if has_corp_suffix:
        entity_type = EntityType.COMPANY
    elif is_nav_element:
        entity_type = EntityType.CATEGORY

    # Resolve event role
    if is_sponsor_context and not evidence.has_booth:
        event_role = EventRole.SPONSOR
    elif is_organizer_context and not evidence.has_booth:
        event_role = EventRole.ORGANIZER
    elif is_sponsor_context and evidence.has_booth:
        # A sponsor that ALSO has a booth is a genuine exhibitor with sponsor tier!
        event_role = EventRole.EXHIBITOR
        reasons.append("Sponsor holds verified booth; classified as exhibiting sponsor")
    else:
        event_role = EventRole.EXHIBITOR

    # Net score bounded between 0.05 and 1.00
    raw_score = max(5.0, min(100.0, points - penalties))
    confidence = round(raw_score / 100.0, 3)

    # -----------------------------------------------------------------------
    # 6. Final Classification Outcome Decision
    # -----------------------------------------------------------------------
    if event_role == EventRole.SPONSOR and not evidence.has_booth:
        return ClassificationResult(
            entity_type=EntityType.COMPANY,
            event_role=EventRole.SPONSOR,
            classification=ExhibitorClassification.SPONSOR,
            confidence=confidence,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=reasons,
        )

    if event_role == EventRole.ORGANIZER:
        return ClassificationResult(
            entity_type=EntityType.ORGANIZATION,
            event_role=EventRole.ORGANIZER,
            classification=ExhibitorClassification.ORGANIZER,
            confidence=confidence,
            is_genuine_exhibitor=False,
            action="REJECT",
            evidence=evidence,
            reasons=reasons,
        )

    if confidence >= 0.70:
        classification = ExhibitorClassification.VERIFIED_EXHIBITOR
        action = "KEEP"
        is_genuine = True
    elif confidence >= 0.45:
        classification = ExhibitorClassification.LIKELY_EXHIBITOR
        action = "KEEP"
        is_genuine = True
    else:
        classification = ExhibitorClassification.UNVERIFIED_COMPANY
        action = "REVIEW"
        is_genuine = False
        reasons.append("Low corroborating evidence; held for manual inspection")

    return ClassificationResult(
        entity_type=entity_type,
        event_role=event_role,
        classification=classification,
        confidence=confidence,
        is_genuine_exhibitor=is_genuine,
        action=action,
        evidence=evidence,
        reasons=reasons,
    )
