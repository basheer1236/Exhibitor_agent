"""Regression tests for offset-step inference (start=0, 20, 40) and hall/stand card name filtering."""
from app.discovery.pagination import detect_pagination
from app.extraction.html_records import extract_html_records


def test_detect_pagination_infers_offset_step_from_start_links():
    base = "https://www.anuga.com/anuga-exhibitors/list-of-exhibitors/"
    links = [
        f"{base}?route=aussteller/blaettern&&start={offset}&paginatevalues=%7B%7D"
        for offset in (0, 20, 40, 60, 80, 4000)
    ]
    res = detect_pagination(base, links)
    assert res["has_pagination"] is True
    sig = res["signals"][0]
    assert sig["parameter"] == "start"
    assert sig["step"] == 20
    assert sig["total_pages"] == 201


def test_html_records_rejects_hall_confexhall_boulevard_as_company_names():
    html = """
    <html><body><div class="results">
      <div class="item">
        <a href="/hall-plan?halle=3.2&standnr=A030"><span>Hall 3.2 | A030</span></a>
      </div>
      <div class="item">
        <a href="/hall-plan?halle=3.2&standnr=A031"><span>Confexhall B030 C039</span></a>
      </div>
      <div class="item">
        <a href="/hall-plan?halle=3.2&standnr=A032"><span>Boulevard 154, Boulevard 154l</span></a>
      </div>
      <div class="item">
        <h3><a href="/exhibitor/birchall">Birchall Tea Imporient (U.K.) Ltd</a></h3>
        <span>Hall 8.1 | B070</span>
      </div>
      <div class="item">
        <h3><a href="/exhibitor/ecopecan">Ecopecan</a></h3>
        <span>Hall 10.2 | F055</span>
      </div>
    </div></body></html>
    """
    recs = extract_html_records(html, "https://www.anuga.com/anuga-exhibitors/list-of-exhibitors/")
    names = [r.company_name for r in recs]
    assert "Hall 3.2 | A030" not in names
    assert "Confexhall B030 C039" not in names
    assert "Boulevard 154, Boulevard 154l" not in names
    assert "Birchall Tea Imporient (U.K.) Ltd" in names
    assert "Ecopecan" in names
