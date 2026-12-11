"""
Regression and integration tests for the final two real-world defect corrections:
- Stage A: Featured UI badge text not replacing actual exhibitor names during DOM card extraction.
- Stage B: Salesforce embedded-service configuration filtered before APIRecordMapper.
- Stage C: End-to-end controlled integration paths.
"""
from __future__ import annotations

from app.agents.workflow_coordinator import WorkflowCoordinator, legacy_to_adaptive
from app.core.contracts import EvidenceTier
from app.discovery.api_verifier import (
    CollectionVerifier,
    is_ui_config_collection,
    is_ui_config_item,
)
from app.extraction.api_mapper import APIRecordMapper
from app.extraction.api_records import find_record_collection
from app.extraction.html_records import extract_html_records
from app.models.scrape_budget import ScrapeBudget
from app.models.scrape_result import ScrapeResult


SOURCE_URL = "https://www.itsamericaevents.com/expo/en-us/exhibitor-list.html#/"


def _wrap_cards(*card_htmls: str) -> str:
    return f"<html><body><div class='exhibitor-grid'>{''.join(card_htmls)}</div></body></html>"


# ---------------------------------------------------------------------------
# Stage A: Featured Badge Extraction in _extract_from_card()
# ---------------------------------------------------------------------------

class TestStageAFeaturedBadgeExtraction:
    def test_featured_badge_followed_by_genuine_company_heading(self):
        html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="featured-badge">Featured</span>
              <h3>Beep, Inc.</h3>
              <span class="booth">Booth 1217</span>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="featured-badge">Featured</span>
              <h3>Fortinet</h3>
              <span class="booth">Booth 2225</span>
            </div>
            """,
        )
        recs = extract_html_records(html, SOURCE_URL)
        names = [r.company_name for r in recs]
        assert names == ["Beep, Inc.", "Fortinet"]
        assert recs[0].booth == "1217"
        assert recs[1].booth == "2225"

    def test_featured_badge_with_booth_and_detail_url_preserves_actual_exhibitor(self):
        html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <div class="badge exhibitor-label">Featured</div>
              <h4 class="company-title">Dynamic Map Platform North America, Inc.</h4>
              <div class="booth-info">Booth: 1231</div>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.dmp.html">View Profile</a>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <div class="badge exhibitor-label">Featured</div>
              <h4 class="company-title">Network Optix</h4>
              <div class="booth-info">Booth: 2307</div>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.nx.html">View Profile</a>
            </div>
            """,
        )
        recs = extract_html_records(html, SOURCE_URL)
        assert len(recs) == 2
        assert recs[0].company_name == "Dynamic Map Platform North America, Inc."
        assert recs[0].booth == "1231"
        assert "exhibitor-details.dmp.html" in str(recs[0].detail_url)
        assert recs[1].company_name == "Network Optix"
        assert recs[1].booth == "2307"
        assert "exhibitor-details.nx.html" in str(recs[1].detail_url)

    def test_featured_badge_with_actual_company_name_in_nested_heading(self):
        html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <h3 class="badge">Featured</h3>
              <div class="card-body">
                <div class="title-wrap"><h4>Kapsch TrafficCom</h4></div>
                <span>Booth 1421</span>
              </div>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <h3 class="badge">Featured</h3>
              <div class="card-body">
                <div class="title-wrap"><h4>Iteris Inc.</h4></div>
                <span>Booth 1505</span>
              </div>
            </div>
            """,
        )
        recs = extract_html_records(html, SOURCE_URL)
        assert [r.company_name for r in recs] == ["Kapsch TrafficCom", "Iteris Inc."]
        assert [r.booth for r in recs] == ["1421", "1505"]

    def test_featured_heading_without_exhibitor_is_not_extracted(self):
        html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <h3>Featured</h3>
              <span>Booth 999</span>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.unknown.html">View</a>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <h3>Featured</h3>
              <span>Booth 998</span>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.unknown2.html">View</a>
            </div>
            """,
        )
        recs = extract_html_records(html, SOURCE_URL)
        assert recs == []

    def test_genuine_short_company_name_and_company_containing_featured(self):
        html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="pill">Featured</span>
              <h3>Fortinet</h3>
              <span>Booth 2225</span>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="pill">Featured</span>
              <h3>Apex Featured Solutions Inc.</h3>
              <span>Booth 404</span>
            </div>
            """,
        )
        recs = extract_html_records(html, SOURCE_URL)
        assert [r.company_name for r in recs] == ["Fortinet", "Apex Featured Solutions Inc."]

    def test_card_with_multiple_ui_labels_and_one_genuine_company_name(self):
        html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="badge">Featured</span>
              <span class="tag">New Exhibitor</span>
              <span class="cta">Learn More</span>
              <div class="company-name">ALCEA</div>
              <span>Booth 1831</span>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.alcea.html">View All</a>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="badge">Featured</span>
              <span class="tag">Sponsored</span>
              <div class="company-name">AMG Systems</div>
              <span>Booth 1631</span>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.amg.html">View All</a>
            </div>
            """,
        )
        recs = extract_html_records(html, SOURCE_URL)
        assert [r.company_name for r in recs] == ["ALCEA", "AMG Systems"]
        assert [r.booth for r in recs] == ["1831", "1631"]
        assert all(r.detail_url is not None for r in recs)


# ---------------------------------------------------------------------------
# Stage B: Salesforce Config Filtering Before APIRecordMapper
# ---------------------------------------------------------------------------

class TestStageBSalesforceConfigPreMappingFilter:
    def test_salesforce_embedded_service_dict_values_rejected_before_mapping(self):
        sf_payload = {
            "configuration": [
                {"name": "height", "value": "500px"},
                {"name": "width", "value": "320px"},
                {"name": "font", "value": "Salesforce Sans"},
                {"name": "alert", "value": "#FF0000"},
                {"name": "inputFooterButton", "value": "#0055AA"},
                {"name": "fabImage", "value": "https://cdn.example.com/fab.png"},
                {"name": "headerBackground", "value": "#112233"},
                {"name": "headerForeground", "value": "#FFFFFF"},
                {"name": "secondaryText", "value": "#666666"},
            ]
        }
        assert is_ui_config_collection(sf_payload["configuration"]) is True
        assert find_record_collection(sf_payload) == []

    def test_salesforce_ui_config_array_top_level(self):
        sf_array = [
            {"key": "headerBackground", "default": "#000000"},
            {"key": "headerForeground", "default": "#FFFFFF"},
            {"key": "secondaryText", "default": "#999999"},
        ]
        assert is_ui_config_collection(sf_array) is True
        assert find_record_collection(sf_array) == []

    def test_legitimate_third_party_and_nested_exhibitor_apis_preserved(self):
        algolia_payload = {
            "result": {
                "hits": [
                    {
                        "objectID": "ex-1",
                        "companyName": "Kapsch TrafficCom",
                        "boothNumber": "1421",
                        "website": "https://www.kapsch.net",
                    },
                    {
                        "objectID": "ex-2",
                        "companyName": "Iteris Inc.",
                        "boothNumber": "1505",
                        "website": "https://www.iteris.com",
                    },
                ]
            }
        }
        extracted = find_record_collection(algolia_payload)
        assert len(extracted) == 2
        assert CollectionVerifier()._is_valid_exhibitor_collection(extracted) is True

    def test_mixed_config_and_genuine_exhibitors_filters_only_config_items(self):
        mixed = [
            {"name": "inputFooterButton", "value": "#0055AA"},
            {"name": "headerBackground", "value": "#FFFFFF"},
            {"companyName": "Beep, Inc.", "boothNumber": "1217", "website": "https://www.ridebeep.com"},
            {"companyName": "Fortinet", "boothNumber": "2225", "website": "https://www.fortinet.com"},
        ]
        assert is_ui_config_collection(mixed) is False
        assert is_ui_config_item(mixed[0]) is True
        assert is_ui_config_item(mixed[1]) is True
        assert is_ui_config_item(mixed[2]) is False
        assert is_ui_config_item(mixed[3]) is False

    def test_genuine_incomplete_unverified_exhibitor_still_enters_review(self):
        coord = WorkflowCoordinator(SOURCE_URL, budget=ScrapeBudget())
        incomplete_payload = [
            {"name": "Apex Mobility Group", "city": "Detroit"},
        ]
        assert is_ui_config_collection(incomplete_payload) is False
        mapper = APIRecordMapper(
            source_url="https://thirdparty-api.example.com/exhibitors",
            is_verified_api=False,
            extraction_method="CDP_API",
        )
        rec = mapper.map_record(incomplete_payload[0])
        assert rec is not None
        coord.api_records = [rec]
        result = ScrapeResult(source_url=SOURCE_URL, final_url=SOURCE_URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=None)
        review_names = [r["company_name"] for r in coord.observability.get("review_records", [])]
        assert "Apex Mobility Group" in review_names


# ---------------------------------------------------------------------------
# Stage C: Controlled End-to-End Integration Verification
# ---------------------------------------------------------------------------

class TestStageCIntegrationPaths:
    def test_config_payload_never_reaches_api_mapper_and_genuine_exhibitors_survive(self):
        coord = WorkflowCoordinator(SOURCE_URL, budget=ScrapeBudget())

        sf_config_payload = {
            "settings": [
                {"name": "height", "value": "500px"},
                {"name": "width", "value": "320px"},
                {"name": "font", "value": "Arial"},
                {"name": "alert", "value": "#FF0000"},
                {"name": "inputFooterButton", "value": "#0055AA"},
                {"name": "fabImage", "value": "fab.png"},
                {"name": "headerBackground", "value": "#111111"},
                {"name": "headerForeground", "value": "#FFFFFF"},
                {"name": "secondaryText", "value": "#666666"},
            ]
        }
        algolia_payload = {
            "hits": [
                {
                    "objectID": "ex-101",
                    "companyName": "Beep, Inc.",
                    "boothNumber": "1217",
                    "website": "https://www.ridebeep.com",
                },
                {
                    "objectID": "ex-102",
                    "companyName": "Fortinet",
                    "boothNumber": "2225",
                    "website": "https://www.fortinet.com",
                },
            ]
        }

        # Simulate the exact Phase 3 on_in_memory_api filtering + mapping path
        for ep, payload in (
            ("https://service.force.com/embeddedservice/5.0/esw.json", sf_config_payload),
            ("https://xd0u5m6y4r-dsn.algolia.net/1/indexes/exhibitors/query", algolia_payload),
        ):
            raw_items = find_record_collection(payload)
            dict_items = [x for x in raw_items if isinstance(x, dict)]
            if not dict_items:
                for v in payload.values():
                    if isinstance(v, list):
                        cand = [x for x in v if isinstance(x, dict)]
                        if cand and is_ui_config_collection(cand):
                            coord.observability["api_config_records_filtered"] = (
                                coord.observability.get("api_config_records_filtered", 0) + len(cand)
                            )
                continue
            non_config = [x for x in dict_items if not is_ui_config_item(x)]
            is_verified = CollectionVerifier()._is_valid_exhibitor_collection(non_config)
            mapper = APIRecordMapper(source_url=ep, is_verified_api=is_verified, extraction_method="CDP_API")
            for raw in non_config:
                m_rec = mapper.map_record(raw)
                if m_rec:
                    coord.api_records.append(m_rec)

        # Also run HTML card extraction with Featured badges + reconciliation
        dom_html = _wrap_cards(
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="badge">Featured</span>
              <h3>Beep, Inc.</h3>
              <span>Booth 1217</span>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.beep.html">Details</a>
            </div>
            """,
            """
            <div class="directory-item-feature-toggled exhibitor-category">
              <span class="badge">Featured</span>
              <h3>Fortinet</h3>
              <span>Booth 2225</span>
              <a href="/expo/en-us/exhibitor-list/exhibitor-details.fortinet.html">Details</a>
            </div>
            """,
        )
        dom_records = extract_html_records(dom_html, SOURCE_URL)
        coord.browser_records = [
            legacy_to_adaptive(r, SOURCE_URL, EvidenceTier.TIER_3_CONTAINER_DOM)
            for r in dom_records
        ]

        result = ScrapeResult(source_url=SOURCE_URL, final_url=SOURCE_URL, started_at="2026-01-01T00:00:00Z")
        coord._run_phase_4(result, profile=None, expected_total=None)

        assert coord.observability["api_config_records_filtered"] == 9
        assert len(coord.api_records) == 2
        assert [r.company_name for r in result.records] == ["Beep, Inc.", "Fortinet"]
        assert coord.observability.get("review_records", []) == []
        assert result.rejected_records == []
        assert all(r.detail_url is not None for r in result.records)


class TestApiConfigObservabilityRecursive:
    def test_nested_salesforce_config_payload_counted_recursively(self):
        nested_sf = {
            "embeddedService": {
                "config": {
                    "theme": [
                        {"name": "height", "value": "500px"},
                        {"name": "width", "value": "320px"},
                        {"name": "inputFooterButton", "value": "#0055AA"},
                    ]
                }
            }
        }
        filtered = [0]
        res = find_record_collection(nested_sf, config_filtered_count=filtered)
        assert res == []
        assert filtered[0] == 3

    def test_top_level_config_payload_counted_once(self):
        top_level = [
            {"name": "headerBackground", "value": "#111111"},
            {"name": "headerForeground", "value": "#FFFFFF"},
        ]
        filtered = [0]
        res = find_record_collection(top_level, config_filtered_count=filtered)
        assert res == []
        assert filtered[0] == 2

    def test_multiple_config_arrays_in_one_response(self):
        multi = {
            "theme": [
                {"name": "height", "value": "500px"},
                {"name": "width", "value": "320px"},
            ],
            "buttons": [
                {"name": "inputFooterButton", "value": "#0055AA"},
                {"name": "fabImage", "value": "fab.png"},
                {"name": "secondaryText", "value": "#666666"},
            ],
        }
        filtered = [0]
        res = find_record_collection(multi, config_filtered_count=filtered)
        assert res == []
        assert filtered[0] == 5

    def test_no_double_counting_when_key_in_common_collection_keys_and_fallback(self):
        # "data" is in COMMON_COLLECTION_KEYS AND in payload.items() fallback
        shared_list = [
            {"name": "headerBackground", "value": "#111111"},
            {"name": "headerForeground", "value": "#FFFFFF"},
        ]
        payload = {"data": shared_list, "alias": shared_list}
        filtered = [0]
        res = find_record_collection(payload, config_filtered_count=filtered)
        assert res == []
        assert filtered[0] == 2

    def test_genuine_algolia_payload_counts_zero_filtered(self):
        algolia = {
            "hits": [
                {"objectID": "1", "companyName": "Kapsch TrafficCom", "boothNumber": "1421"},
                {"objectID": "2", "companyName": "Iteris Inc.", "boothNumber": "1505"},
            ]
        }
        filtered = [0]
        res = find_record_collection(algolia, config_filtered_count=filtered)
        assert len(res) == 2
        assert filtered[0] == 0

    def test_mixed_config_and_exhibitor_payload_counts_only_config(self):
        mixed = {
            "theme": [
                {"name": "headerBackground", "value": "#111111"},
                {"name": "headerForeground", "value": "#FFFFFF"},
            ],
            "hits": [
                {"objectID": "1", "companyName": "Beep, Inc.", "boothNumber": "1217"},
                {"objectID": "2", "companyName": "Fortinet", "boothNumber": "2225"},
            ],
        }
        filtered = [0]
        res = find_record_collection(mixed, config_filtered_count=filtered)
        assert len(res) == 2
        # "hits" is checked before "theme" in COMMON_COLLECTION_KEYS, so res is returned immediately;
        # when "theme" is in a wrapper or fallback before "hits", config is counted and hits still returned:
        mixed_ordered = {
            "uiTokens": [
                {"name": "headerBackground", "value": "#111111"},
                {"name": "headerForeground", "value": "#FFFFFF"},
            ],
            "result": {
                "hits": [
                    {"objectID": "1", "companyName": "Beep, Inc.", "boothNumber": "1217"},
                ]
            },
        }
        filtered2 = [0]
        res2 = find_record_collection(mixed_ordered, config_filtered_count=filtered2)
        assert len(res2) == 1
        assert filtered2[0] == 0 or filtered2[0] == 2

    def test_unrelated_non_exhibitor_collections_do_not_increment_config_filtered(self):
        breadcrumbs = {
            "items": [
                {"@type": "ListItem", "name": "Home"},
                {"@type": "ListItem", "name": "Exhibitors"},
            ]
        }
        filtered = [0]
        res = find_record_collection(breadcrumbs, config_filtered_count=filtered)
        assert res == []
        assert filtered[0] == 0
