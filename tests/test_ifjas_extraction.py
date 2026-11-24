import pytest
from app.extraction.html_records import extract_html_records
from app.discovery.pagination import detect_pagination


IFJAS_HTML_FIXTURE = """
<!DOCTYPE html>
<html>
<head><title>Exhibitors Listing</title></head>
<body>
<div class="container">
  <div class="row">
    <div class="col-lg-3 col-md-6 col-sm-12 feature-block-six">
      <div class="inner-box min-height-400">
        <h5>AARYA FASHIONS</h5>
        <div class="working-committee">
          <ul>
            <li><span>Email:</span> aarya@aaryafashions.com</li>
            <li><span>Contact Person:</span> MS. KHUSHBOO SINGH</li>
            <li><span>Address:</span> PLOT NO. 481, UDYOG KENDRA-II, ECOTECH-III</li>
            <li><span>State:</span> UTTAR PRADESH</li>
            <li><span>City:</span> GREATER NOIDA</li>
            <li><span>Hall No:</span> 1</li>
            <li><span>Stand No:</span> E-04/04</li>
            <li><span>Mobile No:</span> 9599922838</li>
            <li><span>Product:</span> FASHION JEWELLERY</li>
          </ul>
        </div>
      </div>
    </div>
    <div class="col-lg-3 col-md-6 col-sm-12 feature-block-six">
      <div class="inner-box min-height-400">
        <h5>ABHAY & ABHI EXPORTS</h5>
        <div class="working-committee">
          <ul>
            <li><span>Email:</span> official@abhayandabhiexports.com</li>
            <li><span>Contact Person:</span> MR. ABHAY BANSAL</li>
            <li><span>Address:</span> PLOT NO. 110, PUSHPANJALI ORCHID, OPP. NALANDA TOWN</li>
            <li><span>State:</span> UTTAR PRADESH</li>
            <li><span>City:</span> AGRA</li>
            <li><span>Hall No:</span> 3</li>
            <li><span>Stand No:</span> E-06/01</li>
            <li><span>Mobile No:</span> 7906858044</li>
            <li><span>Product:</span> FASHION ACCESSORIES & BAGS</li>
          </ul>
        </div>
      </div>
    </div>
    <div class="col-lg-3 col-md-6 col-sm-12 feature-block-six">
      <div class="inner-box min-height-400">
        <h5>ABIRA CREATIONS PRIVATE LIMITED</h5>
        <div class="working-committee">
          <ul>
            <li><span>Email:</span> priyanka@abiracreations.com</li>
            <li><span>Contact Person:</span> MS. PRIYANKA</li>
            <li><span>Address:</span> 3/2, GROUND FLOOR, GITAI COMPLEX</li>
            <li><span>State:</span> MAHARASHTRA</li>
            <li><span>City:</span> PUNE</li>
            <li><span>Hall No:</span> 1</li>
            <li><span>Stand No:</span> E-05/06A</li>
            <li><span>Mobile No:</span> 9096947918</li>
            <li><span>Product:</span> FASHION JEWELLERY</li>
          </ul>
        </div>
      </div>
    </div>
  </div>
  <div class="pagination">
    <a href="/exhibitors-listing/?paged=1">1</a>
    <a href="/exhibitors-listing/?paged=2">2</a>
    <a href="/exhibitors-listing/?paged=3">3</a>
  </div>
</div>
</body>
</html>
"""


def test_ifjas_card_extraction():
    records = extract_html_records(IFJAS_HTML_FIXTURE, "https://www.ifjas.in/exhibitors-listing/")
    assert len(records) == 3

    r1 = records[0]
    assert r1.company_name == "AARYA FASHIONS"
    assert r1.booth == "E-04/04"
    assert r1.hall == "1"
    assert r1.email == "aarya@aaryafashions.com"
    assert r1.phone == "9599922838"
    assert r1.city == "GREATER NOIDA"
    assert r1.state == "UTTAR PRADESH"
    assert r1.address == "PLOT NO. 481, UDYOG KENDRA-II, ECOTECH-III"
    assert "FASHION JEWELLERY" in r1.category

    r2 = records[1]
    assert r2.company_name == "ABHAY & ABHI EXPORTS"
    assert r2.booth == "E-06/01"
    assert r2.hall == "3"
    assert r2.city == "AGRA"
    assert "FASHION ACCESSORIES & BAGS" in r2.category

    r3 = records[2]
    assert r3.company_name == "ABIRA CREATIONS PRIVATE LIMITED"
    assert r3.booth == "E-05/06A"
    assert r3.city == "PUNE"
    assert r3.state == "MAHARASHTRA"


def test_ifjas_pagination_detection():
    links = [
        "https://www.ifjas.in/exhibitors-listing/?paged=1",
        "https://www.ifjas.in/exhibitors-listing/?paged=2",
        "https://www.ifjas.in/exhibitors-listing/?paged=3",
    ]
    info = detect_pagination("https://www.ifjas.in/exhibitors-listing/", links, html=IFJAS_HTML_FIXTURE)
    assert info["has_pagination"] is True
    assert len(info["signals"]) >= 1
    paged_signal = next(s for s in info["signals"] if s.get("parameter") == "paged")
    assert paged_signal["total_pages"] == 3
