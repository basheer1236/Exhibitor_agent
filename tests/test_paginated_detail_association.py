import pytest
from app.extraction.adapters.scrapling_adapter import _parse_scrapling_internal
from app.extraction.detail_enricher import associate_detail_urls
from app.models.exhibitor import ExhibitorRecord

SAMPLE_TABLE_HTML_PAGE_2 = """
<!DOCTYPE html>
<html>
<body>
    <div class="directory-content">
        <h2>Exhibitor Directory - Page 2 (offset 50)</h2>
        <table class="exhibitor-table">
            <thead>
                <tr>
                    <th>Company Name</th>
                    <th>Hall</th>
                    <th>Booth</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td><a href="/co/asahi-diamond-industrial-india-pvt-ltd">ASAHI DIAMOND INDUSTRIAL INDIA PVT. LTD.</a></td>
                    <td>Hall 1</td>
                    <td>1339</td>
                </tr>
                <tr>
                    <td><a href="/co/ascentrade-india-private-limited">Ascentrade India Private Limited</a></td>
                    <td>Hall 7</td>
                    <td>H7526</td>
                </tr>
                <tr>
                    <td><a href="/co/asets-pte-ltd">ASETS Pte. Ltd.</a></td>
                    <td>Hall 1</td>
                    <td>1241</td>
                </tr>
            </tbody>
        </table>
    </div>
</body>
</html>
"""

def test_scrapling_extracts_detail_url_from_table():
    source_url = "https://portal2026.semiconindia.org/exhibitors?offset=50"
    raw_records = _parse_scrapling_internal(SAMPLE_TABLE_HTML_PAGE_2, source_url)

    assert len(raw_records) == 3
    rec1 = raw_records[0]
    assert rec1["company_name"] == "ASAHI DIAMOND INDUSTRIAL INDIA PVT. LTD."
    assert rec1["booth"] == "1339"
    assert rec1["detail_url"] == "https://portal2026.semiconindia.org/co/asahi-diamond-industrial-india-pvt-ltd"

    rec2 = raw_records[1]
    assert rec2["company_name"] == "Ascentrade India Private Limited"
    assert rec2["booth"] == "H7526"
    assert rec2["detail_url"] == "https://portal2026.semiconindia.org/co/ascentrade-india-private-limited"


def test_paginated_associate_detail_urls():
    source_url = "https://portal2026.semiconindia.org/exhibitors?offset=50"
    records = [
        ExhibitorRecord(company_name="ASAHI DIAMOND INDUSTRIAL INDIA PVT. LTD.", booth="1339", source_url=source_url),
        ExhibitorRecord(company_name="Ascentrade India Private Limited", booth="H7526", source_url=source_url),
        ExhibitorRecord(company_name="ASETS Pte. Ltd.", booth="1241", source_url=source_url),
    ]

    associate_detail_urls(records, SAMPLE_TABLE_HTML_PAGE_2, source_url)

    assert records[0].detail_url == "https://portal2026.semiconindia.org/co/asahi-diamond-industrial-india-pvt-ltd"
    assert records[1].detail_url == "https://portal2026.semiconindia.org/co/ascentrade-india-private-limited"
    assert records[2].detail_url == "https://portal2026.semiconindia.org/co/asets-pte-ltd"
