from app.ui.server import get_scrape_progress, serve_dashboard, api_latest_job
from app.core.progress import progress_tracker


def test_ui_progress_endpoint():
    # 1. Verify get_scrape_progress returns all schema fields
    data = get_scrape_progress()
    assert isinstance(data, dict)
    assert "active" in data
    assert "phase" in data
    assert "message" in data
    assert "percent" in data
    assert "elapsed_seconds" in data
    assert "pages_scraped" in data
    assert "records_found" in data
    assert "details_done" in data
    assert "details_total" in data
    assert "recent_logs" in data

    # 2. Test progress_tracker start, update, and complete
    progress_tracker.start("https://portal2026.semiconindia.org/exhibitors")
    data = get_scrape_progress()
    assert data["active"] is True
    assert data["phase"] == "STARTING"
    assert "https://portal2026.semiconindia.org/exhibitors" in data["message"]

    progress_tracker.update(
        phase="ENRICHMENT",
        message="Enriching profile 45/541: Applied Materials India Pvt. Ltd.",
        percent=65,
        details_done=45,
        details_total=541,
        log_entry="Enriched profile 45/541: Applied Materials India Pvt. Ltd.",
    )
    data = get_scrape_progress()
    assert data["phase"] == "ENRICHMENT"
    assert data["percent"] == 65
    assert data["details_done"] == 45
    assert data["details_total"] == 541
    assert any("Applied Materials" in entry for entry in data["recent_logs"])

    progress_tracker.complete(541)
    data = get_scrape_progress()
    assert data["active"] is False
    assert data["phase"] == "COMPLETE"
    assert data["percent"] == 100


def test_api_latest_job_retrieval():
    job = api_latest_job()
    assert isinstance(job, dict)
    assert "job_id" in job
    assert "records" in job
    assert job["records_count"] > 0
    assert job["success"] is True


def test_dashboard_contains_realtime_widgets():
    response = serve_dashboard()
    html = response.body.decode("utf-8")
    # Check that modern real-time elements are embedded
    assert "liveProgressBar" in html
    assert "livePhaseBadge" in html
    assert "liveTimer" in html
    assert "liveStatPages" in html
    assert "liveStatRecords" in html
    assert "liveStatEnriched" in html
    assert "liveLogBox" in html
    assert "loadLatestBtn" in html
    assert "/api/scrape/progress" in html
    assert "/api/jobs/latest" in html
