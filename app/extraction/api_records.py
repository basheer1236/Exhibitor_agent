from typing import Any

from app.extraction.normalizer import normalize_api_record
from app.models.exhibitor import ExhibitorRecord


COMMON_COLLECTION_KEYS = [
    "data",
    "results",
    "hits",
    "items",
    "records",
    "exhibitors",
    "companies",
    "value",
    "exhibitor",
    "exhibitorslist",
    "list",
]


NON_EXHIBITOR_SCHEMA_TYPES = {
    "listitem", "breadcrumblist", "website", "event",
    "postaladdress", "contactpoint", "geocoordinates",
    "webpage", "imageobject", "readaction", "searchaction",
}

NON_EXHIBITOR_KEYS = {
    "breadcrumb", "breadcrumbs", "breadcrumb_schema", "itemlistelement",
    "jumplabels", "jump_labels", "filters", "facets", "categories", "tags",
    "aggregations", "sort_options", "sortoptions", "pagination", "labels",
}


def _is_exhibitor_dict_list(
    dicts: list[dict],
    source_list_id: int | None = None,
    seen_config_ids: set[int] | None = None,
    config_filtered_count: list[int] | None = None,
) -> bool:
    if not dicts:
        return False
    # If all items are schema.org navigation/metadata types (like ListItem in BreadcrumbList)
    if all(str(d.get("@type", "")).lower() in NON_EXHIBITOR_SCHEMA_TYPES for d in dicts):
        return False
    # If all items only contain jump label / filter metadata fields
    filter_only_keys = {"hasresults", "label", "id", "sortkey", "count", "selected"}
    if all(set(k.lower() for k in d.keys()).issubset(filter_only_keys) for d in dicts):
        return False
    # If all items contain taxonomy/category identifiers (WordPress terms, categories, dropdowns)
    taxonomy_term_keys = {"term_id", "term_taxonomy_id", "taxonomy", "cat_id", "category_id"}
    if all(any(k.lower() in taxonomy_term_keys for k in d.keys()) for d in dicts):
        # Reject unless they also explicitly have company/stand evidence
        company_evidence = {"booth", "stand", "stall", "hall", "company_name", "company", "exhibitor", "post_title", "stand_number"}
        if not any(any(k.lower() in company_evidence for k in d.keys()) for d in dicts):
            return False
    # If all items are country/geo lookup records (iso2, iso3, phonecode, dial_code, or {id, name, code})
    geo_lookup_keys = {"iso2", "iso3", "iso_code", "phonecode", "phone_code", "dial_code", "alpha2", "alpha3", "country_code"}
    geo_only_keys = {"id", "name", "code", "iso2", "iso3", "phonecode", "dial_code", "flag", "emoji", "currency"}
    if all(any(k.lower() in geo_lookup_keys for k in d.keys()) for d in dicts):
        company_evidence = {"booth", "stand", "stall", "hall", "company_name", "company", "exhibitor", "post_title", "stand_number", "website"}
        if not any(any(k.lower() in company_evidence for k in d.keys()) for d in dicts):
            return False
    if all(set(k.lower() for k in d.keys()).issubset(geo_only_keys) for d in dicts) and len(dicts) >= 50:
        return False
    # Reject UI theme / embedded-service configuration arrays lacking exhibitor attributes
    from app.discovery.api_verifier import is_ui_config_collection
    if is_ui_config_collection(dicts):
        if config_filtered_count is not None:
            if seen_config_ids is None or source_list_id is None or source_list_id not in seen_config_ids:
                if seen_config_ids is not None and source_list_id is not None:
                    seen_config_ids.add(source_list_id)
                config_filtered_count[0] += len(dicts)
        return False
    return True


def find_record_collection(
    payload: Any,
    config_filtered_count: list[int] | None = None,
) -> list[dict]:
    seen_config_ids: set[int] = set()
    return _find_record_collection_impl(
        payload,
        seen_config_ids=seen_config_ids,
        config_filtered_count=config_filtered_count,
    )


def _find_record_collection_impl(
    payload: Any,
    seen_config_ids: set[int],
    config_filtered_count: list[int] | None = None,
) -> list[dict]:

    # Case 1:
    # API directly returns a list
    if isinstance(payload, list):
        direct = [
            item
            for item in payload
            if isinstance(item, dict)
        ]
        if direct and _is_exhibitor_dict_list(
            direct,
            source_list_id=id(payload),
            seen_config_ids=seen_config_ids,
            config_filtered_count=config_filtered_count,
        ):
            return direct

        # Handle nested lists / multi-result datasets: e.g. [[{...}, {...}], []]
        candidate_lists = [
            sub for sub in payload
            if isinstance(sub, list) and any(isinstance(x, dict) for x in sub)
        ]
        if candidate_lists:
            best_list = max(candidate_lists, key=lambda s: sum(1 for x in s if isinstance(x, dict)))
            res = [item for item in best_list if isinstance(item, dict)]
            if _is_exhibitor_dict_list(
                res,
                source_list_id=id(best_list),
                seen_config_ids=seen_config_ids,
                config_filtered_count=config_filtered_count,
            ):
                return res

    # Case 2:
    # API returns an object containing a list
    if isinstance(payload, dict):

        for key in COMMON_COLLECTION_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                dicts = [item for item in value if isinstance(item, dict)]
                if dicts and _is_exhibitor_dict_list(
                    dicts,
                    source_list_id=id(value),
                    seen_config_ids=seen_config_ids,
                    config_filtered_count=config_filtered_count,
                ):
                    return dicts

        # Check common wrapper keys (e.g. payload["result"]["hits"])
        for wrap_key in ["result", "data", "response", "content", "payload"]:
            sub = payload.get(wrap_key)
            if isinstance(sub, dict):
                for key in COMMON_COLLECTION_KEYS:
                    value = sub.get(key)
                    if isinstance(value, list):
                        dicts = [item for item in value if isinstance(item, dict)]
                        if dicts and _is_exhibitor_dict_list(
                            dicts,
                            source_list_id=id(value),
                            seen_config_ids=seen_config_ids,
                            config_filtered_count=config_filtered_count,
                        ):
                            return dicts

        # Fallback: inspect any key containing a list of dicts
        for key, value in payload.items():
            if str(key).lower() in NON_EXHIBITOR_KEYS:
                continue
            if isinstance(value, list):
                dicts = [item for item in value if isinstance(item, dict)]
                if dicts and _is_exhibitor_dict_list(
                    dicts,
                    source_list_id=id(value),
                    seen_config_ids=seen_config_ids,
                    config_filtered_count=config_filtered_count,
                ):
                    return dicts
            elif isinstance(value, dict):
                sub_dicts = _find_record_collection_impl(
                    value,
                    seen_config_ids=seen_config_ids,
                    config_filtered_count=config_filtered_count,
                )
                if sub_dicts:
                    return sub_dicts

        # Case 3: API returns a single exhibitor object (e.g. detail endpoint)
        EXHIBITOR_FIELD_SIGNALS = {
            "company_name", "companyname", "company", "exhibitor_name",
            "exhibitorname", "exhibitor", "urn", "stall_number", "stallnumber",
            "booth_number", "boothnumber", "hall_number", "hallnumber",
        }
        for candidate in [payload.get("data"), payload.get("item"), payload.get("result"), payload]:
            if isinstance(candidate, dict):
                cand_keys = {k.lower() for k in candidate.keys()}
                if any(k in cand_keys for k in EXHIBITOR_FIELD_SIGNALS):
                    return [candidate]

    return []


def extract_api_records(
    payload: Any,
    source_url: str,
) -> list[ExhibitorRecord]:

    records = find_record_collection(payload)

    return [
        normalize_api_record(
            record,
            source_url,
        )
        for record in records
    ]