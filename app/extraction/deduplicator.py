from typing import Optional
from app.models.exhibitor import ExhibitorRecord
from app.extraction.normalizer import (
    normalize_company_name,
    normalize_url,
    normalize_string,
)


def _get_identity_keys(record: ExhibitorRecord):
    """
    Extract normalized identity keys in priority order:
    1. exhibitor_id
    2. normalized detail_url
    3. normalized website + normalized company_name
    4. exact normalized company_name (fallback)
    """
    eid = normalize_string(record.exhibitor_id)
    if eid:
        eid = eid.lower()

    durl = normalize_url(record.detail_url) if record.detail_url else None
    if durl:
        durl = durl.rstrip("/").lower()

    norm_name = normalize_company_name(record.company_name).lower()
    
    web = normalize_url(record.website) if record.website else None
    web_key = (web.rstrip("/").lower(), norm_name) if web and norm_name else None

    fallback_name = norm_name if norm_name else None

    return eid, durl, web_key, fallback_name


def _norm_booth(booth: Optional[str]) -> str:
    """Normalize booth string for conflict comparison."""
    val = normalize_string(booth)
    return val.lower() if val else ""


def _has_identity_conflict(target: ExhibitorRecord, candidate: ExhibitorRecord, check_booth: bool = False) -> bool:
    """
    Return True if target and candidate carry conflicting non-empty strong
    identifiers (exhibitor_id, detail_url, or optionally booth), preventing unsafe merges.
    """
    t_eid = (normalize_string(target.exhibitor_id) or "").lower()
    c_eid = (normalize_string(candidate.exhibitor_id) or "").lower()
    if t_eid and c_eid and t_eid != c_eid:
        return True

    t_durl = (normalize_url(target.detail_url) or "").rstrip("/").lower() if target.detail_url else ""
    c_durl = (normalize_url(candidate.detail_url) or "").rstrip("/").lower() if candidate.detail_url else ""
    if t_durl and c_durl and t_durl != c_durl:
        return True

    if check_booth:
        t_booth = _norm_booth(target.booth)
        c_booth = _norm_booth(candidate.booth)
        if t_booth and c_booth and t_booth != c_booth:
            return True

    return False


def _merge_complementary_fields(target: ExhibitorRecord, duplicate: ExhibitorRecord) -> None:
    """
    Fill missing complementary fields on `target` from `duplicate` without
    ever overwriting existing non-empty values on `target`.
    """
    for field_name in ("booth", "hall", "website", "email", "phone", "description", "detail_url"):
        cur_val = getattr(target, field_name, None)
        dup_val = getattr(duplicate, field_name, None)
        cur_empty = cur_val is None or (isinstance(cur_val, str) and not cur_val.strip())
        dup_present = dup_val is not None and (not isinstance(dup_val, str) or bool(dup_val.strip()))
        if cur_empty and dup_present:
            setattr(target, field_name, dup_val)

    for list_field in ("emails", "phones", "category", "products"):
        cur_list = list(getattr(target, list_field, None) or [])
        dup_list = getattr(duplicate, list_field, None) or []
        seen_lower = {str(item).strip().lower() for item in cur_list if str(item).strip()}
        for item in dup_list:
            item_str = str(item).strip()
            if item_str and item_str.lower() not in seen_lower:
                cur_list.append(item)
                seen_lower.add(item_str.lower())
        setattr(target, list_field, cur_list)


def deduplicate_with_stats(
    records: list[ExhibitorRecord],
) -> tuple[list[ExhibitorRecord], int]:
    """
    Deduplicate records using deterministic identity priority:
    1. exhibitor_id
    2. normalized detail_url
    3. normalized website + company_name
    4. exact normalized company_name as a weaker fallback (only when no conflicting booth exists)

    Merges missing complementary fields onto the retained record without
    overwriting existing non-empty values.
    Returns (unique_records, duplicates_removed).
    """
    id_to_rec: dict[str, ExhibitorRecord] = {}
    detail_url_to_rec: dict[str, ExhibitorRecord] = {}
    web_name_to_rec: dict[tuple[str, str], ExhibitorRecord] = {}
    fallback_name_to_rec: dict[str, ExhibitorRecord] = {}

    unique_records: list[ExhibitorRecord] = []
    duplicates_removed = 0

    for record in records:
        eid, durl, web_key, fallback_name = _get_identity_keys(record)

        matched_target: Optional[ExhibitorRecord] = None

        # Priority 1: exhibitor_id
        if eid and eid in id_to_rec:
            matched_target = id_to_rec[eid]

        # Priority 2: normalized detail_url (never merge conflicting exhibitor_ids/booths)
        elif durl and durl in detail_url_to_rec:
            cand_target = detail_url_to_rec[durl]
            if not _has_identity_conflict(cand_target, record):
                matched_target = cand_target

        # Priority 3: normalized website + company_name (never merge conflicting IDs/detail_urls/booths)
        elif web_key and web_key in web_name_to_rec:
            cand_target = web_name_to_rec[web_key]
            if not _has_identity_conflict(cand_target, record):
                matched_target = cand_target

        # Priority 4: exact normalized company_name as a weaker fallback
        elif not eid and not durl and not web_key and fallback_name and fallback_name in fallback_name_to_rec:
            cand_target = fallback_name_to_rec[fallback_name]
            if not _has_identity_conflict(cand_target, record, check_booth=True):
                matched_target = cand_target

        if matched_target is not None:
            _merge_complementary_fields(matched_target, record)
            duplicates_removed += 1
            continue

        # Register identities for the new unique record
        if eid:
            id_to_rec[eid] = record
        if durl:
            detail_url_to_rec[durl] = record
        if web_key:
            web_name_to_rec[web_key] = record
        if not eid and not durl and not web_key and fallback_name:
            fallback_name_to_rec.setdefault(fallback_name, record)

        unique_records.append(record)

    return unique_records, duplicates_removed


def deduplicate_records(
    records: list[ExhibitorRecord],
) -> list[ExhibitorRecord]:
    """Backwards-compatible interface returning only unique records."""
    unique_records, _ = deduplicate_with_stats(records)
    return unique_records