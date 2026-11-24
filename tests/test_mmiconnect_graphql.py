import pytest
from app.extraction.html_records import _is_valid_company_name
from app.extraction.normalizer import normalize_api_record
from app.extraction.api_records import extract_api_records, find_record_collection
from app.discovery.api import evaluate_api_payload
from app.discovery.repeated_elements import find_repeated_elements


def test_ui_color_palette_blacklisted():
    for color in [
        "AMBER", "BLUE", "CYAN", "DEEP-ORANGE", "DEEP-PURPLE",
        "GRAY", "GREEN", "ORANGE", "PINK", "PURPLE", "RED", "TEAL"
    ]:
        assert not _is_valid_company_name(color)
        assert not _is_valid_company_name(color.lower())


def test_find_repeated_elements_ignores_scripts_and_styles():
    html = """
    <html>
      <head>
        <script src="a.js"></script>
        <script src="b.js"></script>
        <script src="c.js"></script>
        <style>.a{}</style>
        <style>.b{}</style>
        <style>.c{}</style>
        <link rel="stylesheet" href="a.css">
        <link rel="stylesheet" href="b.css">
        <link rel="stylesheet" href="c.css">
      </head>
      <body>
        <div>Hello</div>
      </body>
    </html>
    """
    repeated = find_repeated_elements(html)
    sigs = [r["signature"] for r in repeated]
    assert "script" not in sigs
    assert "style" not in sigs
    assert "link" not in sigs


def test_mmi_graphql_customer_unwrapping():
    sample_graphql_item = {
        "customer": {
            "id": 1054046,
            "companyName": "AERZEN MACHINES INDIA PVT. LTD.",
            "country": "India",
            "city": "Vadodara",
            "website": "https://www.aerzen.com",
            "userId": "2fd23130-3cb8-4350-8a27-bfc978a31aff",
            "showId": 115,
            "exhibitorDetail": {
                "boothNo": "J021",
                "hallNo": "6",
                "__typename": "ExhibitorDetail"
            },
            "__typename": "Customer"
        },
        "customerRating": None,
        "appoinment": None,
        "__typename": "InterestedCustomer"
    }

    record = normalize_api_record(
        sample_graphql_item,
        source_url="https://mmiconnect.in/app/catalogue/exhibitors/ifat2026?first=1000"
    )

    assert record.company_name == "AERZEN MACHINES INDIA PVT. LTD."
    assert record.country == "India"
    assert record.city == "Vadodara"
    assert record.booth == "J021"
    assert record.hall == "6"
    assert record.website == "https://www.aerzen.com"
    assert record.detail_url == "https://mmiconnect.in/app/catalogue/exhibitor-detail/ifat2026/115/2fd23130-3cb8-4350-8a27-bfc978a31aff"


def test_mmi_graphql_evaluation():
    graphql_payload = {
        "data": {
            "catalogueQueries": {
                "exhibitorsWithWishListGroup": {
                    "totalCount": 2,
                    "exhibitors": [
                        {
                            "customer": {
                                "id": 1054046,
                                "companyName": "AERZEN MACHINES INDIA PVT. LTD.",
                                "country": "India",
                                "userId": "2fd23130-3cb8-4350-8a27-bfc978a31aff",
                                "showId": 115,
                                "exhibitorDetail": {
                                    "boothNo": "J021",
                                    "hallNo": "6"
                                }
                            }
                        },
                        {
                            "customer": {
                                "id": 1220729,
                                "companyName": "AL HASAN MARINE",
                                "country": "India",
                                "userId": "0405d345-3711-41bf-8bbc-93fd58591246",
                                "showId": 115,
                                "exhibitorDetail": {
                                    "boothNo": "D067",
                                    "hallNo": "4"
                                }
                            }
                        }
                    ]
                }
            }
        }
    }

    eval_result = evaluate_api_payload(
        graphql_payload,
        url="https://mmiconnect.in/graphql"
    )

    assert eval_result["valid_exhibitor_api"] is True
    assert eval_result["useful_records"] == 2
    assert eval_result["records"][0].company_name == "AERZEN MACHINES INDIA PVT. LTD."
    assert eval_result["records"][0].booth == "J021"
    assert eval_result["records"][0].hall == "6"


def test_ui_theme_settings_words_blacklisted():
    for word in [
        "LIGHT", "DARK", "ORIENTATION", "POSITION", "VERTICAL", "HORIZONTAL", "LAYOUT", "THEME"
    ]:
        assert not _is_valid_company_name(word)
        assert not _is_valid_company_name(word.lower())


def test_api_record_mapper_unwraps_customer_and_stall():
    from app.extraction.api_mapper import APIRecordMapper
    mapper = APIRecordMapper(source_url="https://mmiconnect.in/graphql", is_verified_api=True)
    raw = {
        "customer": {
            "id": 1247616,
            "companyName": "BOMROBOT Intelligent Equipment (Xuzhou) Co.,Ltd.",
            "country": "China",
            "city": "Xuzhou",
            "website": "https://sibomindustry.com",
            "userId": "9e52b718-318f-4d3b-a1d8-b6b14088c087",
            "showId": 108,
            "exhibitorDetail": {
                "boothNo": "E12",
                "hallNo": "H7"
            }
        }
    }
    rec = mapper.map_record(raw)
    assert rec is not None
    assert rec.company_name.value == "BOMROBOT Intelligent Equipment (Xuzhou) Co.,Ltd."
    assert rec.booth.value == "E12"
    assert rec.hall.value == "H7"
    assert rec.city.value == "Xuzhou"
    assert rec.country.value == "China"
    assert rec.website.value == "https://sibomindustry.com"


def test_scrape_mmiconnect_directory_execution(monkeypatch):
    from unittest.mock import MagicMock
    from datetime import datetime, timezone
    from app.agents.universal_scraper import _scrape_mmiconnect_directory
    from app.models.scrape_result import ScrapeResult
    from app.models.scrape_budget import ScrapeBudget

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "data": {
            "catalogueQueries": {
                "exhibitorsWithWishListGroup": {
                    "totalCount": 1,
                    "exhibitors": [
                        {
                            "customer": {
                                "id": 1247616,
                                "companyName": "BOMROBOT Intelligent Equipment (Xuzhou) Co.,Ltd.",
                                "country": "China",
                                "city": "Xuzhou",
                                "website": "https://sibomindustry.com",
                                "userId": "9e52b718-318f-4d3b-a1d8-b6b14088c087",
                                "showId": 108,
                                "exhibitorDetail": {
                                    "boothNo": "E12",
                                    "hallNo": "H7"
                                }
                            }
                        }
                    ]
                }
            }
        }
    }

    monkeypatch.setattr("app.agents.universal_scraper.fetch_url", lambda *args, **kwargs: mock_resp)

    url = "https://mmiconnect.in/app/catalogue/exhibitors/bci2026?first=1000"
    result = ScrapeResult(source_url=url, started_at=datetime.now(timezone.utc))
    budget = ScrapeBudget(max_records=50)

    success = _scrape_mmiconnect_directory(url, None, result, budget)
    assert success is True
    assert len(result.records) == 1
    r = result.records[0]
    assert r.company_name == "BOMROBOT Intelligent Equipment (Xuzhou) Co.,Ltd."
    assert r.booth == "E12"
    assert r.hall == "H7"
    assert r.city == "Xuzhou"
    assert r.country == "China"
    assert r.website == "https://sibomindustry.com"
    assert r.detail_url == "https://mmiconnect.in/app/catalogue/exhibitor-detail/bci2026/108/9e52b718-318f-4d3b-a1d8-b6b14088c087"
