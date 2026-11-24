"""
DOM Structural Pattern Recognition Engine.
Automatically identifies repeated cards, data tables, and lists from HTML
using tag hierarchy, CSS class clustering, and DOM tree similarity.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import re
from typing import Any, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag


@dataclass
class DetectedField:
    name: str
    selector: str
    attribute: str = "text"  # text, href, src
    sample_value: str = ""
    confidence: float = 0.8


@dataclass
class DetectedStructure:
    structure_type: str  # "card_grid", "table", "list"
    container_selector: str
    item_count: int
    fields: list[DetectedField] = field(default_factory=list)
    preview_items: list[dict[str, str]] = field(default_factory=list)
    confidence: float = 0.0


def _clean_class_name(class_val: Any) -> list[str]:
    """Extracts non-obfuscated semantic CSS classes."""
    if not class_val:
        return []
    if isinstance(class_val, str):
        classes = class_val.split()
    elif isinstance(class_val, list):
        classes = [str(c) for c in class_val]
    else:
        return []

    clean = []
    for c in classes:
        # Ignore dynamic CSS-in-JS hashes (e.g. css-1a2b3c, sc-xyz123, e123456)
        if len(c) > 28 or re.match(r"^[a-z0-9]{8,}$", c) or re.match(r"^css-[a-z0-9]+$", c):
            continue
        clean.append(c)
    return clean


def _build_minimal_selector(tag: Tag, parent: Optional[Tag] = None) -> str:
    """Builds a specific, clean CSS selector for a tag relative to its parent."""
    tag_name = tag.name.lower()
    classes = _clean_class_name(tag.get("class"))

    # If tag has semantic classes
    for c in classes:
        if any(keyword in c.lower() for keyword in ["name", "title", "company", "booth", "stand", "item", "card", "col", "cell", "link", "desc"]):
            return f"{tag_name}.{c}"

    if classes:
        return f"{tag_name}.{classes[0]}"

    return tag_name


def _infer_field_name(tag: Tag, text: str, attr: str = "text") -> str:
    """Infers semantic field name based on tag attributes and text content."""
    classes = " ".join(_clean_class_name(tag.get("class"))).lower()
    tag_id = str(tag.get("id", "")).lower()
    tag_name = tag.name.lower()
    combined_meta = f"{tag_name} {classes} {tag_id}"

    # Check attribute and metadata
    if attr == "href" or tag_name == "a":
        if any(k in combined_meta for k in ["website", "external", "web", "url"]):
            return "website"
        if any(k in combined_meta for k in ["profile", "detail", "view", "link"]):
            return "detail_url"
        if "mailto:" in str(tag.get("href", "")):
            return "email"
        return "detail_url"

    if attr == "src" or tag_name == "img":
        return "logo_image"

    # Match text semantics
    text_lower = text.lower()
    if any(k in combined_meta for k in ["booth", "stand", "stall"]) or re.search(r"\b(booth|stand|hall)\s*[:#]?\s*[a-z0-9\-]+", text_lower):
        return "booth"
    if any(k in combined_meta for k in ["hall", "pavilion"]):
        return "hall"
    if any(k in combined_meta for k in ["country", "nation", "city", "location"]):
        return "country"
    if any(k in combined_meta for k in ["category", "sector", "industry"]):
        return "category"
    if tag_name in ["h1", "h2", "h3", "h4", "h5", "h6"] or any(k in combined_meta for k in ["name", "title", "company", "exhibitor"]):
        return "company_name"
    if any(k in combined_meta for k in ["desc", "description", "summary", "about"]) or len(text) > 80:
        return "description"

    return "text_field"


def detect_repeated_structures(html: str, source_url: str = "") -> list[DetectedStructure]:
    """
    Scans HTML and returns ranked list of candidate repeated data structures
    (tables, card grids, repeating list items).
    """
    soup = BeautifulSoup(html, "html.parser")
    results: list[DetectedStructure] = []

    # -------------------------------------------------------------
    # 1. HTML Table Detection (Direct & Reliable)
    # -------------------------------------------------------------
    for table in soup.find_all("table"):
        tbody = table.find("tbody") or table
        rows = tbody.find_all("tr", recursive=False)
        if len(rows) < 2:
            continue

        # Extract headers if present
        headers = []
        thead = table.find("thead")
        if thead:
            for th in thead.find_all(["th", "td"]):
                headers.append(th.get_text(strip=True).lower().replace(" ", "_"))

        # Find columns
        sample_row = rows[0]
        cells = sample_row.find_all(["td", "th"], recursive=False)
        if not cells:
            continue

        fields = []
        for idx, cell in enumerate(cells):
            name = headers[idx] if idx < len(headers) and headers[idx] else f"column_{idx+1}"
            link = cell.find("a", href=True)
            if link:
                fields.append(DetectedField(name=f"{name}_url", selector=f"td:nth-child({idx+1}) a", attribute="href", sample_value=link["href"]))
            fields.append(DetectedField(name=name, selector=f"td:nth-child({idx+1})", attribute="text", sample_value=cell.get_text(strip=True)[:100]))

        # Generate sample records
        preview = []
        for row in rows[:100]:
            row_cells = row.find_all(["td", "th"], recursive=False)
            item = {}
            for idx, c in enumerate(row_cells):
                col_name = headers[idx] if idx < len(headers) and headers[idx] else f"column_{idx+1}"
                item[col_name] = c.get_text(" ", strip=True)
            if item:
                preview.append(item)

        # Build table selector
        table_cls = _clean_class_name(table.get("class"))
        table_sel = f"table.{table_cls[0]} tbody tr" if table_cls else "table tbody tr"

        results.append(
            DetectedStructure(
                structure_type="table",
                container_selector=table_sel,
                item_count=len(rows),
                fields=fields,
                preview_items=preview,
                confidence=0.95,
            )
        )

    # -------------------------------------------------------------
    # 2. Repeating Card & Grid Containers Detection
    # -------------------------------------------------------------
    parent_candidate_counts = Counter()
    parent_map = {}

    for tag in soup.find_all(["div", "li", "article", "section"]):
        classes = _clean_class_name(tag.get("class"))
        if not classes:
            continue
        primary_cls = classes[0]
        tag_key = f"{tag.name}.{primary_cls}"

        parent = tag.parent
        if parent and isinstance(parent, Tag):
            parent_classes = _clean_class_name(parent.get("class"))
            p_sel = f"{parent.name}.{parent_classes[0]}" if parent_classes else parent.name
            full_key = f"{p_sel} > {tag_key}"
            parent_candidate_counts[full_key] += 1
            parent_map[full_key] = (parent, tag)

    for selector_key, count in parent_candidate_counts.most_common(15):
        if count < 3:
            continue

        parent, sample_child = parent_map[selector_key]
        child_tag_name = sample_child.name
        child_classes = _clean_class_name(sample_child.get("class"))
        child_sel = f"{child_tag_name}.{child_classes[0]}" if child_classes else child_tag_name
        full_container_selector = f"{selector_key}"

        # Match all children
        matching_elements = parent.find_all(child_tag_name, class_=child_classes[0] if child_classes else None, recursive=False)
        if not matching_elements:
            matching_elements = parent.select(f"> {child_sel}")
        if len(matching_elements) < 3:
            continue

        # Inspect fields inside sample children
        fields_found: dict[str, DetectedField] = {}
        for sample in matching_elements[:3]:
            # Look for headings (company / title)
            headings = sample.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
            for h in headings:
                txt = h.get_text(strip=True)
                if txt and "company_name" not in fields_found:
                    rel_sel = _build_minimal_selector(h, sample)
                    fields_found["company_name"] = DetectedField(
                        name="company_name",
                        selector=rel_sel,
                        attribute="text",
                        sample_value=txt[:100],
                        confidence=0.9,
                    )

            # Look for links
            for link in sample.find_all("a", href=True):
                href = link["href"].strip()
                if not href or href.startswith("javascript:") or href == "#":
                    continue
                full_href = urljoin(source_url, href) if source_url else href
                field_name = _infer_field_name(link, link.get_text(strip=True), attr="href")
                if field_name not in fields_found:
                    rel_sel = _build_minimal_selector(link, sample)
                    fields_found[field_name] = DetectedField(
                        name=field_name,
                        selector=rel_sel,
                        attribute="href",
                        sample_value=full_href,
                        confidence=0.85,
                    )

            # Look for text blocks (booth, hall, description)
            for p in sample.find_all(["p", "span", "div"]):
                txt = p.get_text(strip=True)
                if not txt or len(txt) > 300:
                    continue
                field_name = _infer_field_name(p, txt, attr="text")
                if field_name not in ["text_field", "company_name"] and field_name not in fields_found:
                    rel_sel = _build_minimal_selector(p, sample)
                    fields_found[field_name] = DetectedField(
                        name=field_name,
                        selector=rel_sel,
                        attribute="text",
                        sample_value=txt[:100],
                        confidence=0.8,
                    )

        # Build preview records
        preview_records = []
        for el in matching_elements[:100]:
            rec = {}
            for f_name, f_spec in fields_found.items():
                target = el.select_one(f_spec.selector)
                if target:
                    if f_spec.attribute == "href":
                        rec[f_name] = urljoin(source_url, target.get("href", "")) if source_url else target.get("href", "")
                    elif f_spec.attribute == "src":
                        rec[f_name] = urljoin(source_url, target.get("src", "")) if source_url else target.get("src", "")
                    else:
                        rec[f_name] = target.get_text(" ", strip=True)
            if rec:
                preview_records.append(rec)

        confidence = 0.85 if "company_name" in fields_found else 0.70
        results.append(
            DetectedStructure(
                structure_type="card_grid" if "grid" in selector_key or "card" in selector_key else "list",
                container_selector=full_container_selector,
                item_count=len(matching_elements),
                fields=list(fields_found.values()),
                preview_items=preview_records,
                confidence=confidence,
            )
        )

    # Sort candidates by item count and confidence
    results.sort(key=lambda s: (s.confidence, s.item_count), reverse=True)
    return results
