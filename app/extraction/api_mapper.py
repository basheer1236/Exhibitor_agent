"""
Adaptive API Record Mapper.
Maps raw JSON entity dictionaries into AdaptiveExhibitorRecord contracts
with field-level provenance, assigning TIER_1_VERIFIED_API only to verified API sources.
"""

import json
from typing import Any, Optional

from app.core.contracts import (
    AdaptiveExhibitorRecord,
    CandidateProvenance,
    EvidenceTier,
    FieldProvenance,
)
from app.extraction.normalizer import (
    extract_all_emails,
    extract_all_phones,
    normalize_company_name,
    normalize_string,
    normalize_website,
)


class APIRecordMapper:
    """
    Transforms raw JSON dictionary items from collection or detail APIs
    into AdaptiveExhibitorRecord instances with complete field provenance.
    """

    def __init__(self, source_url: str, is_verified_api: bool = True, extraction_method: Optional[str] = None):
        self.source_url = source_url
        self.is_verified_api = is_verified_api
        self.extraction_method = extraction_method or ("API" if is_verified_api else "UNVERIFIED_API")
        self.evidence_tier = (
            EvidenceTier.TIER_1_VERIFIED_API
            if is_verified_api
            else EvidenceTier.TIER_4_HEURISTIC_REGEX
        )
        self.method = "API_PAYLOAD" if is_verified_api else "UNVERIFIED_API"

    def map_record(self, raw_data: dict[str, Any]) -> Optional[AdaptiveExhibitorRecord]:
        """Convert single raw JSON item into an AdaptiveExhibitorRecord."""
        if not raw_data or not isinstance(raw_data, dict):
            return None

        # Unwrap nested exhibitor, company, customer, client, account dictionary if present
        inner_obj = None
        for wrap_key in ["customer", "exhibitor", "company", "client", "account", "node", "item"]:
            if isinstance(raw_data.get(wrap_key), dict):
                inner_obj = raw_data[wrap_key]
                break

        effective_data = dict(raw_data)
        if inner_obj:
            for k, v in inner_obj.items():
                if v is not None and k not in effective_data:
                    effective_data[k] = v

        # Also unwrap nested stall, exhibitorDetail, boothDetail
        for det_key in ["stall", "exhibitorDetail", "exhibitor_detail", "boothDetail", "booth_detail"]:
            det_val = effective_data.get(det_key) or (inner_obj.get(det_key) if inner_obj else None)
            if isinstance(det_val, dict):
                for k, v in det_val.items():
                    if v is not None:
                        if k in ["name", "stall_name", "booth_number", "boothNo", "booth"]:
                            effective_data.setdefault("booth", v)
                        elif k in ["hallNo", "hall_number", "hallName", "hall"]:
                            effective_data.setdefault("hall", v)
                        effective_data.setdefault(f"{det_key}_{k}", v)

        # Build normalized lookups for robust case-insensitive and snake/camelCase matching
        lookup_lower = {str(k).lower().strip(): v for k, v in effective_data.items() if v is not None}
        lookup_clean = {str(k).lower().replace("_", "").replace("-", "").strip(): v for k, v in effective_data.items() if v is not None}

        def get_field_val(candidates: list[str]) -> Any:
            for c in candidates:
                if c in effective_data and effective_data[c]:
                    return effective_data[c]
                c_clean = c.lower().replace("_", "").replace("-", "").strip()
                if c_clean in lookup_clean and lookup_clean[c_clean]:
                    return lookup_clean[c_clean]
                c_lower = c.lower().strip()
                if c_lower in lookup_lower and lookup_lower[c_lower]:
                    return lookup_lower[c_lower]
            return None

        # 1. Company Name (Required for a valid record)
        name_val = get_field_val(["c", "company_name", "companyname", "company", "name", "n", "title", "exhibitor_name", "stallcompanyname", "firm"])
        company_name_raw = str(name_val).strip() if name_val else None

        if not company_name_raw:
            return None

        clean_name = normalize_company_name(company_name_raw)
        if not clean_name:
            return None

        # Build raw snippet truncated to <= 200 chars
        raw_snippet = json.dumps(raw_data, ensure_ascii=False)
        if len(raw_snippet) > 200:
            raw_snippet = raw_snippet[:197] + "..."

        name_provenance = FieldProvenance(
            value=clean_name,
            evidence_tier=self.evidence_tier,
            source_url=self.source_url,
            extraction_method=self.method,
            raw_snippet=raw_snippet,
        )

        # 2. Exhibitor ID
        ex_id_val = get_field_val(["id", "exhibitor_id", "exhibitorid", "company_id", "companyid", "exhid", "stand_id"])
        exhibitor_id = str(ex_id_val).strip() if ex_id_val else None

        # 3. Description
        description_prov = None
        desc_val = get_field_val(["description", "about", "bio", "overview", "company_profile", "companyprofile", "details", "summary"])
        if desc_val:
            raw_d = str(desc_val)
            if "<" in raw_d and ">" in raw_d:
                from bs4 import BeautifulSoup
                raw_d = BeautifulSoup(raw_d, "html.parser").get_text(" ", strip=True)
            desc_text = normalize_string(raw_d)
            if desc_text and desc_text.lower() not in {"null", "none"}:
                description_prov = FieldProvenance(
                    value=desc_text,
                    evidence_tier=self.evidence_tier,
                    source_url=self.source_url,
                    extraction_method=self.method,
                    raw_snippet=raw_snippet,
                )

        # 4. Website
        website_prov = None
        web_val = get_field_val(["website", "web", "url", "homepage", "site", "company_url", "w", "wd"])
        if web_val:
            web_text = normalize_website(str(web_val))
            if web_text:
                website_prov = FieldProvenance(
                    value=web_text,
                    evidence_tier=self.evidence_tier,
                    source_url=self.source_url,
                    extraction_method=self.method,
                    raw_snippet=raw_snippet,
                )

        # 5. Email & Emails List
        email_prov = None
        emails_list: list[str] = []
        for k in ["email", "emails", "contact_email", "mail", "emailaddress", "email_address"]:
            v = get_field_val([k])
            if v and str(v).lower().strip() not in {"hidden", "null", "none"}:
                found = extract_all_emails(str(v))
                for em in found:
                    if em not in emails_list:
                        emails_list.append(em)

        if emails_list:
            email_prov = FieldProvenance(
                value=emails_list[0],
                evidence_tier=self.evidence_tier,
                source_url=self.source_url,
                extraction_method=self.method,
                raw_snippet=raw_snippet,
            )

        # 6. Phone & Phones List
        phone_prov = None
        phones_list: list[str] = []
        for k in ["phone", "phones", "telephone", "mobile", "contact_phone", "telephoneno", "telephone_no", "mobileno", "mobile_no"]:
            v = get_field_val([k])
            if v and str(v).lower().strip() not in {"hidden", "null", "none"}:
                found = extract_all_phones(str(v))
                for ph in found:
                    if ph not in phones_list:
                        phones_list.append(ph)

        if phones_list:
            phone_prov = FieldProvenance(
                value=phones_list[0],
                evidence_tier=self.evidence_tier,
                source_url=self.source_url,
                extraction_method=self.method,
                raw_snippet=raw_snippet,
            )

        # 7. Booth and Hall
        booth_prov = None
        booth_val = get_field_val(["booth", "stand", "stall", "booth_number", "stand_number", "stallname", "stall_name", "boothno", "booth_no", "stallno", "stall_no", "stall_number", "stallnumber", "space", "s"])
        if booth_val:
            b_text = normalize_string(str(booth_val))
            if b_text and b_text.lower() not in {"null", "none"}:
                booth_prov = FieldProvenance(
                    value=b_text,
                    evidence_tier=self.evidence_tier,
                    source_url=self.source_url,
                    extraction_method=self.method,
                    raw_snippet=raw_snippet,
                )

        hall_prov = None
        hall_val = get_field_val(["hall", "pavilion", "building", "hallname", "hall_name", "hallid", "hallno", "hall_no", "hall_number", "hallnumber", "h"])
        if hall_val:
            h_text = normalize_string(str(hall_val))
            if h_text and h_text.lower() not in {"null", "none"}:
                hall_prov = FieldProvenance(
                    value=h_text,
                    evidence_tier=self.evidence_tier,
                    source_url=self.source_url,
                    extraction_method=self.method,
                    raw_snippet=raw_snippet,
                )

        # 8. Address, City, State, Country
        address_prov = None
        addr_val = get_field_val(["address", "street", "street_address", "location"])
        if not addr_val:
            addr_parts = [
                str(get_field_val([k])).strip()
                for k in ["address1", "address2", "city", "state", "postalcode", "country"]
                if get_field_val([k]) and str(get_field_val([k])).lower().strip() not in {"null", "none", "hidden"}
            ]
            if addr_parts:
                addr_val = ", ".join(dict.fromkeys(addr_parts))
        if addr_val:
            addr_text = normalize_string(str(addr_val))
            if addr_text:
                address_prov = FieldProvenance(
                    value=addr_text,
                    evidence_tier=self.evidence_tier,
                    source_url=self.source_url,
                    extraction_method=self.method,
                    raw_snippet=raw_snippet,
                )

        city_prov = None
        city_val = get_field_val(["city", "cityname", "town"])
        if city_val:
            city_prov = FieldProvenance(
                value=normalize_string(str(city_val)),
                evidence_tier=self.evidence_tier,
                source_url=self.source_url,
                extraction_method=self.method,
                raw_snippet=raw_snippet,
            )

        state_prov = None
        state_val = get_field_val(["state", "statename", "province", "region"])
        if state_val:
            state_prov = FieldProvenance(
                value=normalize_string(str(state_val)),
                evidence_tier=self.evidence_tier,
                source_url=self.source_url,
                extraction_method=self.method,
                raw_snippet=raw_snippet,
            )

        country_prov = None
        country_val = get_field_val(["country", "countryname", "nation"])
        if country_val:
            country_prov = FieldProvenance(
                value=normalize_string(str(country_val)),
                evidence_tier=self.evidence_tier,
                source_url=self.source_url,
                extraction_method=self.method,
                raw_snippet=raw_snippet,
            )

        # 9. Categories and Products
        categories: list[str] = []
        for k in ["categories", "category", "sectors", "industries", "segments"]:
            val = get_field_val([k])
            if val:
                if isinstance(val, list):
                    for c in val:
                        c_str = normalize_string(str(c))
                        if c_str and c_str not in categories:
                            categories.append(c_str)
                elif isinstance(val, str):
                    for c in val.split(","):
                        c_str = normalize_string(c)
                        if c_str and c_str not in categories:
                            categories.append(c_str)

        products: list[str] = []
        for k in ["products", "product_list", "exhibits"]:
            val = get_field_val([k])
            if val:
                if isinstance(val, list):
                    for p in val:
                        p_str = normalize_string(str(p))
                        if p_str and p_str not in products:
                            products.append(p_str)

        # 10. Detail URL
        detail_url = None
        for k in ["detail_url", "detailurl", "profile_url", "url", "link"]:
            val = get_field_val([k])
            if val and isinstance(val, str):
                u_str = val.strip()
                if any(p in u_str.lower() for p in ["/exhibitor", "/company", "/profile", "/stand", "/detail"]):
                    detail_url = u_str
                    break

        return AdaptiveExhibitorRecord(
            exhibitor_id=exhibitor_id,
            company_name=name_provenance,
            description=description_prov,
            website=website_prov,
            email=email_prov,
            emails=emails_list,
            phone=phone_prov,
            phones=phones_list,
            address=address_prov,
            country=country_prov,
            city=city_prov,
            state=state_prov,
            booth=booth_prov,
            hall=hall_prov,
            category=categories,
            products=products,
            detail_url=detail_url,
            source_url=self.source_url,
            provenance_context=CandidateProvenance(
                source_url=self.source_url,
                extraction_method=self.extraction_method,
                api_endpoint=self.source_url,
                is_verified_api=self.is_verified_api,
            ),
        )
