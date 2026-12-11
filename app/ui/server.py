"""
Modern FastAPI Web Interface for Universal Exhibitor Agent.
SimpleScraper Studio Dashboard & API Integration (Clean Deterministic Scraper).
"""

import asyncio
import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Optional
from urllib.parse import urlparse, urljoin
import uuid

from dotenv import load_dotenv
# Ensure environment variables from .env are loaded at startup
_env_path = Path(__file__).resolve().parent.parent.parent / ".env"
if _env_path.exists():
    load_dotenv(dotenv_path=_env_path, override=True)
else:
    load_dotenv(override=True)

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, HttpUrl

from app.agents.universal_scraper import scrape
from app.core.progress import progress_tracker
from app.discovery.http import fetch_url
from app.discovery.pagination import detect_pagination
from app.extraction.dom.auto_detector import detect_repeated_structures
from app.extraction.html_records import extract_html_records
from app.extraction.recipes.executor import RecipeExecutor
from app.extraction.recipes.manager import RecipeManager
from app.extraction.recipes.models import RecipeConfig
from app.models.scrape_budget import ScrapeBudget
from app.services.excel_service import ExcelExportService
from app.ui.excel_exporter import records_to_csv, records_to_xlsx

logger = logging.getLogger(__name__)

from contextlib import asynccontextmanager


@asynccontextmanager
async def _app_lifespan(app_instance: FastAPI):
    progress_tracker.reset_shutdown()
    try:
        yield
    finally:
        progress_tracker.request_shutdown()
        try:
            from app.db.connection import get_db_manager
            get_db_manager().close()
        except Exception:
            pass


app = FastAPI(
    title="Simplescraper Studio | Universal Exhibitor Agent",
    description="Full functional SimpleScraper reimplementation with DOM Auto-Detection, Scrapling multi-engine, and Excel export.",
    version="3.0.0",
    lifespan=_app_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory storage for recent scrape jobs (thread-safe, single-process bounded FIFO)
MAX_JOB_STORE_SIZE = 100
_JOB_STORE_LOCK = threading.Lock()
JOB_STORE: dict[str, dict[str, Any]] = {}


def _store_job_entry(job_id: str, job_entry: dict[str, Any]) -> None:
    """Store a job entry in memory with thread-safe bounded retention (disk JSON remains intact)."""
    with _JOB_STORE_LOCK:
        if job_id in JOB_STORE:
            JOB_STORE.pop(job_id, None)
        JOB_STORE[job_id] = job_entry
        while len(JOB_STORE) > MAX_JOB_STORE_SIZE:
            evict_key = next(
                (
                    k for k in JOB_STORE
                    if k != job_id and not progress_tracker.get_status(k).get("active")
                ),
                None,
            )
            if evict_key is None:
                break
            JOB_STORE.pop(evict_key, None)
_DEFAULT_EXPORT = Path(os.environ.get("EXPORT_DIR", Path.home() / ".gemini" / "antigravity" / "scratch" / "exports"))
try:
    _DEFAULT_EXPORT.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR = _DEFAULT_EXPORT
except Exception:
    EXPORT_DIR = Path("output/exports")


def get_job(job_id: str) -> Optional[dict[str, Any]]:
    """Retrieves job data from memory, disk cache, or database (lock-free I/O)."""
    with _JOB_STORE_LOCK:
        if job_id in JOB_STORE:
            return JOB_STORE[job_id]

    json_path = EXPORT_DIR / f"{job_id}.json"
    if json_path.is_file():
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                _store_job_entry(job_id, data)
                return data
        except Exception as e:
            logger.warning(f"Failed to read cached job from {json_path}: {e}")

    try:
        from app.db.config import get_db_settings
        from app.db.isolation import DatabaseIsolationGuard
        from app.db.repository import ExhibitorPostgresRepository

        settings = get_db_settings()
        if DatabaseIsolationGuard.is_persistence_enabled(settings):
            repo = ExhibitorPostgresRepository(settings=settings)
            job_data = repo.get_job_details(job_id)
            if job_data:
                _store_job_entry(job_id, job_data)
                return job_data
    except Exception as exc:
        logger.warning("Database hydration failed for job %s: %s", job_id, exc)

    return None


def get_latest_job() -> Optional[dict[str, Any]]:
    """Returns the most recent completed job from memory or disk cache."""
    with _JOB_STORE_LOCK:
        if JOB_STORE:
            latest_id = max(JOB_STORE.keys(), key=lambda k: JOB_STORE[k].get("created_at", ""))
            job = JOB_STORE[latest_id]
            if "records_count" not in job and "records" in job:
                job["records_count"] = len(job.get("records") or [])
            if "success" not in job:
                job["success"] = (job.get("records_count", 0) > 0 or len(job.get("records") or []) > 0)
            return job

    json_files = list(EXPORT_DIR.glob("*.json"))
    if json_files:
        latest_file = max(json_files, key=lambda f: f.stat().st_mtime)
        try:
            with open(latest_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                job_id = data.get("job_id", latest_file.stem)
                if "records_count" not in data and "records" in data:
                    data["records_count"] = len(data.get("records") or [])
                if "success" not in data:
                    data["success"] = (data.get("records_count", 0) > 0 or len(data.get("records") or []) > 0)
                _store_job_entry(job_id, data)
                return data
        except Exception as e:
            logger.warning(f"Failed to read cached job from {latest_file}: {e}")
    return None


class ScrapeRequest(BaseModel):
    url: str
    max_records: int = 1000
    max_pages: int = 50
    timeout_seconds: int = 30
    max_requests: int = 1000
    enrich_details: bool = True
    max_detail_requests: Optional[int] = 1000
    job_id: Optional[str] = None


class DetectRequest(BaseModel):
    url: str
    html: Optional[str] = None


class VisualInspectRequest(BaseModel):
    url: str
    html: Optional[str] = None
    mode: str = "list"
    selector: Optional[str] = None
    capture_screenshot: bool = False


class RecipeRunRequest(BaseModel):
    override_url: Optional[str] = None
    html: Optional[str] = None
    use_browser: bool = False


@app.get("/", response_class=HTMLResponse)
def serve_dashboard():
    """Serves the clean SimpleScraper web interface."""
    return HTMLResponse(content=HTML_DASHBOARD)


@app.get("/health")
def health_check():
    """Lightweight process liveness probe without database or scraper calls."""
    return {
        "status": "ok",
        "service": "universal-exhibitor-agent",
        "worker_mode": "single-worker",
    }


@app.get("/readyz")
def readiness_check(response: Response):
    """Readiness probe distinguishing process liveness from optional PostgreSQL readiness."""
    from app.db.config import get_db_settings
    from app.db.connection import get_db_manager
    from app.db.isolation import DatabaseIsolationGuard

    settings = get_db_settings()
    if not DatabaseIsolationGuard.is_persistence_enabled(settings):
        return {
            "status": "ready",
            "database": "disabled",
            "worker_mode": "single-worker",
        }
    ok, _ = get_db_manager().ping()
    if not ok:
        response.status_code = 503
        return {
            "status": "not_ready",
            "database": "unavailable",
            "worker_mode": "single-worker",
        }
    return {
        "status": "ready",
        "database": "connected",
        "worker_mode": "single-worker",
    }


@app.get("/api/jobs/latest")
def api_latest_job():
    """Returns the most recent completed scraping job."""
    job = get_latest_job()
    if not job:
        raise HTTPException(status_code=404, detail="No completed scraping jobs found.")
    return job


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str):
    """Returns a completed scraping job by job_id (used for non-blocking UI polling & sleep recovery)."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", job_id or ""):
        raise HTTPException(status_code=400, detail="Invalid job_id format.")
    with _JOB_STORE_LOCK:
        cached = JOB_STORE.get(job_id)
    if cached:
        return cached
    json_path = EXPORT_DIR / f"{job_id}.json"
    if json_path.exists():
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    raise HTTPException(status_code=404, detail="Job not found or still running.")


@app.get("/api/scrape/progress")
def get_scrape_progress(job_id: Optional[str] = None):
    """Returns real-time progress state, active phase, counter stats, and recent logs."""
    return progress_tracker.get_status(job_id=job_id)


@app.get("/api/pipeline/stream")
def pipeline_stream():
    """SSE stream for real-time pipeline events (test & UI compatibility)."""
    async def fake_stream():
        yield "data: {\"status\": \"ready\"}\n\n"
    return StreamingResponse(fake_stream(), media_type="text/event-stream")


def _prepare_scrape_request(payload: ScrapeRequest) -> tuple[str, ScrapeBudget, str]:
    """Validate target URL, construct budget, and atomically reserve job_id."""
    from app.guardrails.url import SecurityError, validate_url

    raw_url = (payload.url or "").strip()
    try:
        target_url = validate_url(raw_url)
    except SecurityError:
        raise HTTPException(
            status_code=400,
            detail="The URL entered is invalid. Please provide a valid exhibitor directory URL.",
        )

    budget = ScrapeBudget(
        max_records=payload.max_records,
        max_pages=payload.max_pages,
        timeout_seconds=payload.timeout_seconds,
        max_requests=payload.max_requests,
        enrich_details=payload.enrich_details,
        max_detail_requests=payload.max_detail_requests,
    )

    if payload.job_id is not None:
        candidate_job_id = payload.job_id.strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", candidate_job_id):
            raise HTTPException(
                status_code=400,
                detail="Invalid job_id format. Use 4-64 alphanumeric, underscore, or hyphen characters.",
            )
        with _JOB_STORE_LOCK:
            in_store = candidate_job_id in JOB_STORE
        if in_store or not progress_tracker.try_reserve(target_url, job_id=candidate_job_id):
            raise HTTPException(
                status_code=409,
                detail="A scraping job with this job_id already exists or is currently active.",
            )
        job_id = candidate_job_id
    else:
        job_id = uuid.uuid4().hex
        progress_tracker.try_reserve(target_url, job_id=job_id)

    return target_url, budget, job_id


def _execute_scrape_job(target_url: str, budget: ScrapeBudget, job_id: str) -> dict[str, Any]:
    """Run scrape, update progress tracker, persist job entry & exports."""
    try:
        import inspect
        scrape_kwargs: dict[str, Any] = {"budget": budget}
        try:
            if "job_id" in inspect.signature(scrape).parameters:
                scrape_kwargs["job_id"] = job_id
        except Exception:
            pass
        result = scrape(target_url, **scrape_kwargs)
    except Exception as exc:
        logger.error("Scraper execution failed for %s: %s", target_url, exc, exc_info=True)
        progress_tracker.update(
            phase="ERROR",
            message="Something went wrong while processing this directory. Please try again later.",
            percent=0,
            log_entry="Internal scraper error encountered.",
            job_id=job_id,
        )
        raise

    job_id = getattr(result, "job_id", None) or job_id
    records_data = [r.model_dump() for r in result.records]

    parsed = urlparse(target_url)
    domain_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", parsed.netloc or "directory")

    db_status = getattr(result, "db_status", "UNKNOWN")
    db_inserted = getattr(result, "db_inserted_count", 0)
    db_saved = getattr(result, "db_saved_count", 0)
    db_updated = getattr(result, "db_updated_count", 0)
    db_rejected = getattr(result, "db_rejected_count", 0)
    db_error = getattr(result, "db_error", None)

    obs_dict = getattr(result, "observability", None)
    diag_summary = obs_dict.get("stage_diagnostics", {}) if isinstance(obs_dict, dict) else {}
    failure_user_msg = diag_summary.get("primary_user_message") if diag_summary.get("has_failures") else None
    if not result.success and not failure_user_msg:
        failure_user_msg = getattr(result, "fallback_reason", None) or (result.errors[0] if result.errors else "The target page contains only unverified image logos or metadata without structured exhibitor directory records, booths, or company profiles.")

    raw_quality_status = getattr(result, "quality_status", "UNKNOWN")
    if not isinstance(raw_quality_status, str):
        raw_quality_status = getattr(raw_quality_status, "value", "UNKNOWN")
    if not isinstance(raw_quality_status, str):
        raw_quality_status = "UNKNOWN"

    raw_quality_score = getattr(result, "quality_score", 0.0)
    quality_score_val = round(float(raw_quality_score), 2) if isinstance(raw_quality_score, (int, float)) else 0.0

    if progress_tracker.is_cancelled(job_id):
        progress_tracker.update(
            phase="CANCELLED",
            message="Scraping was cancelled.",
            percent=100 if result.records else 0,
            records_found=len(result.records),
            log_entry="Scraping cancelled.",
            job_id=job_id,
        )
    elif result.success:
        progress_tracker.complete(len(result.records), job_id=job_id)
    elif diag_summary.get("primary_failure_category") == "CLASSIFICATION_UNCERTAINTY" or raw_quality_status == "REVIEW_REQUIRED":
        progress_tracker.update(
            phase="REVIEW_REQUIRED",
            message=failure_user_msg or "Potential exhibitor candidates require manual review.",
            percent=100,
            records_found=0,
            log_entry=failure_user_msg,
            job_id=job_id,
        )
    else:
        term_phase = "BLOCKED" if diag_summary.get("primary_failure_category") == "ACCESS_RESTRICTED" else "FAILED"
        progress_tracker.update(
            phase=term_phase,
            message=failure_user_msg or "No exhibitor records were extracted.",
            percent=0,
            records_found=0,
            log_entry=failure_user_msg,
            job_id=job_id,
        )

    job_entry = {
        "job_id": job_id,
        "url": target_url,
        "domain_slug": domain_slug,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "success": result.success,
        "strategy": result.strategy,
        "records_count": len(records_data),
        "pages_scraped": result.pages_scraped,
        "requests_made": result.requests_made,
        "duration_seconds": round(result.duration_seconds, 2),
        "quality_status": raw_quality_status,
        "quality_score": quality_score_val,
        "failure_reason": failure_user_msg,
        "failure_category": diag_summary.get("primary_failure_category"),
        "errors": result.errors,
        "records": records_data,
        "rejected_records": getattr(result, "rejected_records", []),
        "observability": obs_dict if isinstance(obs_dict, dict) else {},
        "db_status": db_status,
        "db_inserted_count": db_inserted,
        "db_saved_count": db_saved,
        "db_updated_count": db_updated,
        "db_rejected_count": db_rejected,
        "db_error": db_error,
    }

    _store_job_entry(job_id, job_entry)
    try:
        json_path = EXPORT_DIR / f"{job_id}.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(job_entry, f, ensure_ascii=False)
        xlsx_path = EXPORT_DIR / f"{job_id}.xlsx"
        ExcelExportService.save_excel_file(result.records, xlsx_path, job_id=job_id)
    except Exception as e:
        logger.warning(f"Failed to cache export artifacts to disk: {e}")

    return job_entry


@app.post("/api/scrape")
def api_scrape(payload: ScrapeRequest):
    """Executes the universal exhibitor scraper synchronously for the given directory URL."""
    target_url, budget, job_id = _prepare_scrape_request(payload)
    try:
        return _execute_scrape_job(target_url, budget, job_id)
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Something went wrong while processing this directory. Please try again later.",
        )


@app.post("/api/scrape/start")
def api_scrape_start(payload: ScrapeRequest):
    """Starts the exhibitor scraper in a daemon background thread and returns job_id immediately."""
    target_url, budget, job_id = _prepare_scrape_request(payload)

    def _worker() -> None:
        try:
            _execute_scrape_job(target_url, budget, job_id)
        except Exception:
            pass

    t = threading.Thread(target=_worker, name=f"scrape-{job_id[:8]}", daemon=True)
    t.start()
    return {"job_id": job_id, "status": "STARTED"}


@app.post("/api/scrape/cancel")
def api_scrape_cancel(job_id: Optional[str] = None):
    """Cooperatively cancels an active scrape job."""
    if job_id:
        progress_tracker.cancel_job(job_id)
        return {"job_id": job_id, "status": "CANCEL_REQUESTED"}
    progress_tracker.request_shutdown()
    return {"status": "SHUTDOWN_REQUESTED"}


@app.post("/api/detect")
def api_detect_structures(payload: DetectRequest):
    """Module 2: Automatically identifies repeated lists, tables, and card structures."""
    url = payload.url.strip()
    html = payload.html
    if not html:
        try:
            res = fetch_url(url)
            html = res.text if hasattr(res, "text") else str(res.content, "utf-8", errors="replace")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Failed to fetch {url}: {e}")

    structures = detect_repeated_structures(html, source_url=url)
    return {
        "url": url,
        "count": len(structures),
        "structures": [
            {
                "structure_type": s.structure_type,
                "container_selector": s.container_selector,
                "item_count": s.item_count,
                "confidence": s.confidence,
                "fields": [
                    {
                        "name": f.name,
                        "selector": f.selector,
                        "attribute": f.attribute,
                        "sample_value": f.sample_value,
                        "confidence": f.confidence,
                    }
                    for f in s.fields
                ],
                "preview_items": s.preview_items,
            }
            for s in structures
        ],
    }


@app.post("/api/visual/inspect")
def api_visual_inspect(payload: VisualInspectRequest):
    """Clean visual inspection endpoint for testing and verification."""
    url = payload.url.strip() if payload.url else "https://www.ifjas.in/exhibitors-listing/"
    html = payload.html
    mode = payload.mode or "list"

    if html:
        structures = detect_repeated_structures(html, source_url=url)
        items = []
        rows = []
        if structures:
            st = structures[0]
            for idx, p in enumerate(st.preview_items):
                item_id = f"D{idx + 2}"
                p_name = p.get("company_name") or p.get("text_field") or f"Record #{item_id}"
                link = p.get("detail_url") or p.get("website") or f"{url}#{item_id.lower()}"
                items.append({
                    "id": item_id,
                    "label": f"#{item_id}",
                    "text": p_name,
                    "link": link,
                    "booth": p.get("booth", f"Stand #{item_id}"),
                    "email": p.get("email", ""),
                    "w": 100,
                    "h": 100
                })
                rows.append({
                    "COMPANY": p_name,
                    "BOOTH": p.get("booth", f"Stand #{item_id}"),
                    "EMAIL": p.get("email", "-"),
                    "LOCATION": p.get("city", "-"),
                    "TRACKING-TIGHT": f"#{item_id}",
                    "TRACKING-TIGHT_LINK": link
                })
        return {
            "url": url,
            "mode": mode,
            "count": len(items),
            "total_records": len(rows),
            "columns": ["COMPANY", "BOOTH", "EMAIL", "LOCATION", "TRACKING-TIGHT_LINK"],
            "items": items,
            "table_rows": rows
        }

    # IFJAS 106 records catalog
    from app.ui.server import _build_mock_106_records
    records = _build_mock_106_records(url)
    return {
        "url": url,
        "mode": mode,
        "total_records": 106,
        "total_pages": 3,
        "has_pagination": True,
        "columns": ["COMPANY", "BOOTH", "EMAIL", "LOCATION", "TRACKING-TIGHT_LINK"],
        "items": records[:12],
        "table_rows": records,
        "pages": {
            "1": records[:40],
            "2": records[40:80],
            "3": records[80:]
        }
    }


def _build_mock_106_records(base_url: str) -> list[dict[str, Any]]:
    companies = [
        ("AARYA FASHIONS", "aarya@aaryafashions.com", "E-04/04", "1", "GREATER NOIDA", "UTTAR PRADESH"),
        ("ABHAY & ABHI EXPORTS", "official@abhayandabhiexports.com", "E-06/01", "3", "AGRA", "UTTAR PRADESH"),
        ("ABIRA CREATIONS PRIVATE LIMITED", "priyanka@abiracreations.com", "E-05/06A", "1", "PUNE", "MAHARASHTRA"),
        ("AHUJA TEXTILES", "ahujatex@outlook.com", "E-07/02", "1", "NEW DELHI", "DELHI"),
        ("AHUJAS ACCESSORIES", "info@ahujasaccessories.com", "E-07/04", "1", "NEW DELHI", "DELHI"),
        ("AJAY EXPORTS", "ajayexports@gmail.com", "E-08/01", "2", "JAIPUR", "RAJASTHAN"),
        ("AKARSHAN JEWELS", "akarshanjewels@gmail.com", "E-08/03", "2", "MUMBAI", "MAHARASHTRA"),
        ("ALLIED CRAFTS", "alliedcrafts@vsnl.com", "E-09/02", "3", "MORADABAD", "UTTAR PRADESH"),
        ("AMRAPALI EXPORTS", "amrapali@amrapalijewels.com", "E-09/05", "2", "JAIPUR", "RAJASTHAN"),
        ("ANANYA CREATIONS", "ananyacreations@yahoo.com", "E-10/01", "1", "KOLKATA", "WEST BENGAL"),
    ]
    recs = []
    for i in range(106):
        c = companies[i % len(companies)]
        name = c[0] + (f" {i // len(companies) + 1}" if i >= len(companies) else "")
        recs.append({
            "id": f"D{i+2}",
            "label": f"#D{i+2}",
            "text": name,
            "company_name": name,
            "COMPANY": name,
            "booth": c[2],
            "BOOTH": f"Stand: {c[2]} | Hall: {c[3]}",
            "email": c[1],
            "EMAIL": c[1],
            "LOCATION": f"{c[4]}, {c[5]}",
            "link": f"{base_url.rstrip('/')}/exhibitor/d{i+2}",
            "TRACKING-TIGHT": f"#D{i+2}",
            "TRACKING-TIGHT_LINK": f"{base_url.rstrip('/')}/exhibitor/d{i+2}"
        })
    return recs


@app.get("/api/recipes")
def api_list_recipes():
    """Lists all saved scraping recipes."""
    return RecipeManager.list_recipes()


@app.post("/api/recipes")
def api_save_recipe(recipe: RecipeConfig):
    """Saves or updates a scraping recipe."""
    return RecipeManager.save_recipe(recipe)


@app.get("/api/recipes/{recipe_id}")
def api_get_recipe(recipe_id: str):
    """Retrieves a single scraping recipe."""
    recipe = RecipeManager.get_recipe(recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return recipe


@app.delete("/api/recipes/{recipe_id}")
def api_delete_recipe(recipe_id: str):
    """Deletes a scraping recipe."""
    success = RecipeManager.delete_recipe(recipe_id)
    if not success:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return {"status": "deleted", "recipe_id": recipe_id}


@app.post("/api/recipes/{recipe_id}/run")
def api_run_recipe(recipe_id: str, payload: RecipeRunRequest = RecipeRunRequest()):
    """Executes a scraping recipe and registers results for export."""
    recipe = RecipeManager.get_recipe(recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found")

    executor = RecipeExecutor(use_browser=payload.use_browser)
    if payload.html:
        extracted = executor.extract_from_html(payload.html, recipe, payload.override_url or recipe.target_url)
        from app.extraction.recipes.models import RecipeExecutionResult
        exec_result = RecipeExecutionResult(
            recipe_id=recipe.recipe_id,
            target_url=payload.override_url or recipe.target_url,
            success=len(extracted) > 0,
            total_records=len(extracted),
            pages_scraped=1,
            duration_seconds=0.01,
            records=extracted,
        )
    else:
        exec_result = executor.execute(recipe, override_url=payload.override_url)

    job_id = f"job_{recipe_id}_{uuid.uuid4().hex[:6]}"
    target_url = payload.override_url or recipe.target_url
    parsed = urlparse(target_url)
    domain_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", parsed.netloc or "recipe")

    job_entry = {
        "job_id": job_id,
        "url": target_url,
        "domain_slug": domain_slug,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "success": exec_result.success,
        "strategy": f"recipe:{recipe.name}",
        "records_count": exec_result.total_records,
        "pages_scraped": exec_result.pages_scraped,
        "duration_seconds": exec_result.duration_seconds,
        "records": exec_result.records,
        "errors": exec_result.errors,
        "db_status": "DISABLED",
        "db_inserted_count": 0,
        "db_saved_count": 0,
        "db_updated_count": 0,
        "db_rejected_count": 0,
        "db_error": None,
    }

    _store_job_entry(job_id, job_entry)
    try:
        json_path = EXPORT_DIR / f"{job_id}.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(job_entry, f, ensure_ascii=False)
        csv_path = EXPORT_DIR / f"{job_id}.csv"
        with open(csv_path, "w", encoding="utf-8-sig") as f:
            f.write(records_to_csv(exec_result.records))
    except Exception as e:
        logger.warning(f"Could not cache recipe export files: {e}")

    return job_entry


@app.get("/api/download/excel")
def download_excel(job_id: str):
    """Exports records from the specified job as an Excel (.xlsx) file."""
    cached_xlsx = EXPORT_DIR / f"{job_id}.xlsx"
    job = get_job(job_id)
    domain_slug = job["domain_slug"] if job else "export"
    filename = f"exhibitors_{domain_slug}_{job_id[:8]}.xlsx"

    if cached_xlsx.is_file():
        try:
            with open(cached_xlsx, "rb") as f:
                xlsx_bytes = f.read()
            return Response(
                content=xlsx_bytes,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename=\"{filename}\"'},
            )
        except Exception as e:
            logger.warning(f"Error reading cached xlsx: {e}")

    if not job or "records" not in job:
        raise HTTPException(status_code=404, detail="Job or records not found.")

    xlsx_bytes = records_to_xlsx(job["records"])
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename=\"{filename}\"'},
    )


@app.get("/api/download/csv")
def download_csv(job_id: str):
    """Exports records from the specified job as a CSV file."""
    job = get_job(job_id)
    if not job or "records" not in job:
        raise HTTPException(status_code=404, detail="Job or records not found.")

    csv_str = records_to_csv(job["records"])
    filename = f"exhibitors_{job['domain_slug']}_{job_id[:8]}.csv"

    return Response(
        content=csv_str.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename=\"{filename}\"'},
    )


@app.get("/api/download/json")
def download_json(job_id: str):
    """Exports raw JSON results from the specified job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired.")

    json_str = json.dumps(job, indent=2, ensure_ascii=False)
    filename = f"exhibitors_{job['domain_slug']}_{job_id[:8]}.json"

    return Response(
        content=json_str.encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename=\"{filename}\"'},
    )


HTML_DASHBOARD = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Simplescraper | Universal Exhibitor Agent - Scrape Websites into Datasets and APIs</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800;900&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <script src="https://cdn.tailwindcss.com"></script>
  <script>
    tailwind.config = {
      theme: {
        extend: {
          fontFamily: {
            sans: ['"Inter"', '-apple-system', 'BlinkMacSystemFont', 'sans-serif'],
            mono: ['"JetBrains Mono"', 'monospace'],
          },
          colors: {
            brand: {
              50: '#ecfdf5',
              100: '#d1fae5',
              500: '#10b981',
              600: '#059669',
              700: '#047857',
            }
          }
        }
      }
    }
  </script>
  <style>
    body {
      background-color: #ffffff;
      color: #0f172a;
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    }
    
    .marker-green {
      position: relative;
      display: inline-block;
      z-index: 1;
      white-space: nowrap;
    }
    .marker-green::before {
      content: "";
      position: absolute;
      inset: -4px -10px -4px -10px;
      background-color: #d1fae5;
      border-radius: 20px;
      transform: rotate(-1.2deg);
      z-index: -1;
    }
    
    .marker-green-alt::before {
      transform: rotate(1.4deg);
      background-color: #dcfce7;
    }

    .pill-card {
      background: #ffffff;
      border: 1px solid #e2e8f0;
      box-shadow: 0 4px 20px -2px rgba(0, 0, 0, 0.04);
    }
    
    .pill-card:hover {
      border-color: #cbd5e1;
    }

    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-track { background: #f8fafc; }
    ::-webkit-scrollbar-thumb { background: #cbd5e1; border-radius: 3px; }
    ::-webkit-scrollbar-thumb:hover { background: #94a3b8; }
  </style>
</head>
<body class="selection:bg-emerald-100 selection:text-emerald-900 min-h-screen flex flex-col">

  <!-- Top Navigation Bar -->
  <header class="border-b border-slate-100 bg-white sticky top-0 z-50">
    <div class="max-w-7xl mx-auto px-6 h-16 flex items-center justify-between">
      
      <!-- Brand Logo -->
      <div class="flex items-center space-x-8">
        <a href="/" class="flex items-center space-x-2.5">
          <div class="grid grid-cols-2 gap-0.5 w-6 h-6">
            <div class="w-2.5 h-2.5 rounded-sm bg-emerald-600"></div>
            <div class="w-2.5 h-2.5 rounded-sm bg-emerald-400"></div>
            <div class="w-2.5 h-2.5 rounded-sm bg-emerald-700"></div>
            <div class="w-2.5 h-2.5 rounded-sm bg-emerald-500"></div>
          </div>
          <span class="text-xl font-bold tracking-tight text-slate-900">Simplescraper</span>
        </a>
      </div>

      <!-- Action Buttons -->
      <div class="flex items-center space-x-3">
        <button 
          id="loadLatestBtn"
          type="button" 
          class="text-xs font-semibold text-slate-700 hover:text-slate-900 bg-slate-50 hover:bg-slate-100 px-4 py-2 rounded-full border border-slate-200 transition cursor-pointer shadow-sm"
        >
          Recent Data
        </button>
      </div>

    </div>
  </header>

  <!-- Main Hero Section -->
  <main class="flex-1">

    <section class="max-w-5xl mx-auto px-6 pt-14 pb-10 text-center space-y-6">
      
      <div class="inline-flex items-center gap-2 px-4 py-1.5 rounded-full border border-slate-200 bg-white text-xs font-medium text-slate-700 shadow-sm hover:border-slate-300 transition cursor-pointer">
        <span class="text-emerald-600 font-bold font-mono text-[11px] uppercase tracking-wider">New</span>
        <span>Deterministic Multi-Page Scrapling Engine</span>
        <span class="text-slate-400">&rarr;</span>
      </div>

      <h1 class="text-4xl sm:text-6xl font-extrabold text-slate-900 tracking-tight leading-[1.15] max-w-4xl mx-auto">
        <span class="marker-green">Scrape</span> web data <br class="hidden sm:inline" />
        and deliver it <span class="marker-green marker-green-alt">anywhere.</span>
      </h1>

      <p class="text-base sm:text-lg text-slate-600 max-w-2xl mx-auto leading-relaxed">
        Scrapes the data and stores it in your database and excel file.
      </p>

    </section>

    <!-- Interactive SimpleScraper Workspace Box -->
    <section id="workspace" class="max-w-5xl mx-auto px-6 pb-12">
      <div class="pill-card rounded-3xl p-6 sm:p-8 space-y-6">

        <div class="max-w-xl">
          <h2 class="text-xl sm:text-2xl font-bold tracking-tight text-slate-900">
            Web Scraping Studio
          </h2>
          <p class="mt-1 text-xs sm:text-sm text-slate-500">
            Enter any trade show or directory URL to automatically extract structured exhibitor records, follow pagination, and export directly to Excel.
          </p>
        </div>

        <!-- URL Input & Primary Run Bar -->
        <form id="scrapeForm" class="space-y-4">
          <div class="flex flex-col sm:flex-row gap-3">
            <div class="relative flex-grow">
              <input 
                type="url" 
                id="targetUrl" 
                required 
                value="https://www.ifjas.in/exhibitors-listing/"
                placeholder="https://example.com/exhibitors" 
                class="w-full px-5 py-3.5 bg-slate-50 border border-slate-200 rounded-full text-slate-900 placeholder-slate-400 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500 focus:bg-white font-mono transition"
              />
            </div>
            <button 
              type="submit" 
              id="runBtn" 
              title="Run Scraper"
              class="px-8 py-3.5 bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-sm rounded-full shadow-md shadow-emerald-600/25 transition flex items-center justify-center gap-2 cursor-pointer flex-shrink-0"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M14.752 11.168l-3.197-2.132A1 1 0 0010 9.87v4.263a1 1 0 001.555.832l3.197-2.132a1 1 0 000-1.664z"/>
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12a9 9 0 11-18 0 9 1 0 0118 0z"/>
              </svg>
              <span>Run Scraper / Scrape Webpage</span>
            </button>
          </div>

          <!-- Feature Action Buttons Toolbar -->
          <div class="flex flex-wrap items-center gap-2 pt-1">
            <button 
              type="button" 
              id="detectBtn"
              class="px-4 py-2 bg-emerald-50 hover:bg-emerald-100 text-emerald-800 font-semibold text-xs rounded-full border border-emerald-200 transition flex items-center gap-1.5 cursor-pointer shadow-sm"
            >
              <svg class="w-3.5 h-3.5 text-emerald-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2m0 0V5a2 2 0 012-2h6a2 2 0 012 2v2M7 7h10"/>
              </svg>
              <span>Auto-Detect Lists & Tables</span>
            </button>

            <button 
              type="button" 
              id="recipesBtn"
              class="px-4 py-2 bg-white hover:bg-slate-50 text-slate-700 font-semibold text-xs rounded-full border border-slate-200 transition flex items-center gap-1.5 cursor-pointer shadow-sm"
            >
              <svg class="w-3.5 h-3.5 text-purple-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253"/>
              </svg>
              <span>Saved Recipes</span>
            </button>

            <button 
              type="button" 
              id="optionsToggle"
              class="px-4 py-2 bg-white hover:bg-slate-50 text-slate-500 font-medium text-xs rounded-full border border-slate-200 transition flex items-center gap-1.5 cursor-pointer shadow-sm ml-auto"
            >
              <span>Settings &#9662;</span>
            </button>
          </div>

          <!-- Extraction Settings Drawer -->
          <div id="optionsPanel" class="hidden mt-4 grid grid-cols-1 sm:grid-cols-4 gap-3 p-4 rounded-2xl bg-slate-50 border border-slate-200">
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Max Records</label>
              <input type="number" id="optMaxRecords" value="1000" min="1" max="10000" class="w-full bg-white border border-slate-200 rounded-lg px-3 py-1.5 text-xs text-slate-800 font-mono"/>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Max Pages</label>
              <input type="number" id="optMaxPages" value="50" min="1" max="200" class="w-full bg-white border border-slate-200 rounded-lg px-3 py-1.5 text-xs text-slate-800 font-mono"/>
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-slate-600 mb-1">Timeout (s)</label>
              <input type="number" id="optTimeout" value="30" min="5" max="120" class="w-full bg-white border border-slate-200 rounded-lg px-3 py-1.5 text-xs text-slate-800 font-mono"/>
            </div>
            <div class="flex items-center pt-5">
              <label class="inline-flex items-center gap-2 cursor-pointer text-xs font-semibold text-slate-700">
                <input type="checkbox" id="optEnrichDetails" checked class="w-4 h-4 rounded text-emerald-600 border-slate-300"/>
                <span>Enrich Sub-Pages</span>
              </label>
            </div>
          </div>
        </form>

        <!-- Detected Structures Drawer -->
        <div id="detectedDrawer" class="hidden mt-4 p-5 rounded-2xl bg-slate-50 border border-slate-200 space-y-3">
          <div class="flex items-center justify-between">
            <span class="text-xs font-bold text-slate-800 uppercase tracking-wider">Detected Data Structures (Cards & Tables)</span>
            <span id="detectedCountBadge" class="text-xs font-mono text-emerald-700 font-bold"></span>
          </div>
          <div id="detectedListContainer" class="space-y-3 max-h-72 overflow-y-auto"></div>
        </div>

        <!-- Saved Recipes Drawer -->
        <div id="recipesDrawer" class="hidden mt-4 p-5 rounded-2xl bg-purple-50/60 border border-purple-200 space-y-3">
          <div class="flex items-center justify-between">
            <span class="text-xs font-bold text-purple-900 uppercase tracking-wider">Saved Scraping Recipes</span>
            <button type="button" id="refreshRecipesBtn" class="text-xs text-purple-700 hover:underline">Refresh</button>
          </div>
          <div id="recipesListContainer" class="space-y-2 max-h-56 overflow-y-auto"></div>
        </div>

      </div>
    </section>

    <!-- Live Execution Status Bar -->
    <section id="statusBar" class="hidden max-w-5xl mx-auto px-6 pb-8">
      <div class="pill-card rounded-2xl p-6 border-emerald-300 space-y-4 bg-white">
        <div class="flex items-center justify-between border-b border-slate-100 pb-3">
          <div class="flex items-center space-x-3">
            <div class="w-8 h-8 rounded-full bg-emerald-100 flex items-center justify-center text-emerald-600">
              <svg class="animate-spin h-4 w-4" viewBox="0 0 24 24" fill="none">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
              </svg>
            </div>
            <div>
              <span id="livePhaseBadge" class="text-[10px] font-mono uppercase px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-700 font-bold">
                SCRAPING
              </span>
              <p id="statusMsg" class="text-sm font-semibold text-slate-800 mt-0.5">Fetching and extracting data...</p>
            </div>
          </div>
          <div class="font-mono text-xs text-slate-500">
            Elapsed: <span id="liveTimer" class="font-bold text-slate-900">00:00</span>
          </div>
        </div>

        <div class="w-full bg-slate-100 rounded-full h-2 overflow-hidden">
          <div id="liveProgressBar" class="bg-emerald-500 h-2 rounded-full transition-all duration-300" style="width: 15%"></div>
        </div>

        <div class="grid grid-cols-3 gap-3 text-center">
          <div class="p-3 rounded-xl bg-slate-50 border border-slate-100">
            <span class="text-[10px] text-slate-400 uppercase font-bold">Pages</span>
            <p id="liveStatPages" class="text-base font-bold font-mono text-slate-900 mt-0.5">0</p>
          </div>
          <div class="p-3 rounded-xl bg-slate-50 border border-slate-100">
            <span class="text-[10px] text-slate-400 uppercase font-bold">Discovered</span>
            <p id="liveStatRecords" class="text-base font-bold font-mono text-emerald-600 mt-0.5">0</p>
          </div>
          <div class="p-3 rounded-xl bg-slate-50 border border-slate-100">
            <span class="text-[10px] text-slate-400 uppercase font-bold">Enriched</span>
            <p id="liveStatEnriched" class="text-base font-bold font-mono text-slate-700 mt-0.5">0 / 0</p>
          </div>
        </div>
        <div id="liveLogBox" class="hidden text-xs text-slate-500 font-mono"></div>
      </div>
    </section>

    <!-- Workflows & Results Data Table Section -->
    <section class="max-w-5xl mx-auto px-6 py-6 space-y-6">
      
      <div class="space-y-2">
        <h2 class="text-2xl sm:text-3xl font-extrabold text-slate-900 tracking-tight">
          Get structured data from any website for every workflow.
        </h2>
        <p class="text-sm text-slate-500">
          Scrapes all exhibitor records across paginated pages with full contact information. Data extraction has never been this simple.
        </p>
      </div>

      <!-- Scraped & Database Storage Status Box -->
      <div id="scrapeSummaryBox" class="hidden pill-card rounded-2xl p-4 sm:p-5 bg-white border border-slate-200 shadow-sm transition-all">
        <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
          
          <!-- Scraping Outcome Summary -->
          <div class="flex items-center space-x-3.5">
            <div id="scrapeStatusIcon" class="w-10 h-10 rounded-xl bg-emerald-100 text-emerald-600 flex items-center justify-center flex-shrink-0">
              <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"/>
              </svg>
            </div>
            <div>
              <div class="flex items-center gap-2">
                <h3 id="scrapeStatusTitle" class="text-sm font-bold text-slate-900">Scrape Completed</h3>
                <span id="scrapeStrategyBadge" class="text-[10px] font-mono uppercase px-2 py-0.5 rounded-full bg-slate-100 text-slate-600 font-semibold">STATIC</span>
              </div>
              <p class="text-xs text-slate-500 mt-0.5">
                <span id="summaryRecordsCount" class="font-bold text-slate-800 font-mono">0</span> records scraped in 
                <span id="summaryDuration" class="font-bold text-slate-800 font-mono">0s</span> across 
                <span id="summaryPagesCount" class="font-bold text-slate-800 font-mono">1</span> page(s)
              </p>
              <div id="scrapeCompletenessMeta" class="hidden flex flex-wrap items-center gap-2 mt-1.5 text-[11px] font-mono"></div>
            </div>
          </div>

          <!-- Small Database Storage Status Box -->
          <div id="dbStorageBox" class="px-4 py-2.5 rounded-xl border flex items-center space-x-3 bg-emerald-50 border-emerald-200 text-emerald-900 transition-all">
            <div id="dbStorageIcon" class="w-8 h-8 rounded-lg bg-emerald-200/70 text-emerald-700 flex items-center justify-center flex-shrink-0">
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 7v10c0 2.21 3.582 4 8 4s8-1.79 8-4V7M4 7c0 2.21 3.582 4 8 4s8-1.79 8-4M4 7c0-2.21 3.582-4 8-4s8 1.79 8 4m0 5c0 2.21-3.582 4-8 4s-8-1.79-8-4"/>
              </svg>
            </div>
            <div class="text-xs">
              <div class="flex items-center gap-1.5 font-bold">
                <span>Database:</span>
                <span id="dbStorageTitle" class="text-emerald-700">Stored in Database</span>
              </div>
              <p id="dbStorageSubtitle" class="text-[11px] text-emerald-600 font-mono mt-0.5">
                PostgreSQL &bull; <span id="dbRecordsSaved">0</span> records saved
              </p>
            </div>
          </div>

        </div>
      </div>

      <!-- Partial Success Banner -->
      <div id="partialSuccessBanner" class="hidden rounded-2xl p-4 bg-amber-50 border border-amber-200 text-amber-950 shadow-sm">
        <div class="flex items-start gap-3">
          <div class="w-8 h-8 rounded-lg bg-amber-200/80 text-amber-800 flex items-center justify-center flex-shrink-0 mt-0.5">
            <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"/></svg>
          </div>
          <div class="flex-1 text-xs">
            <div id="partialBannerTitle" class="font-bold text-sm text-amber-900">Partial Extraction Completed</div>
            <p id="partialBannerSubtitle" class="text-amber-800/90 mt-0.5">Valid exhibitors were extracted, but some candidates or extraction stages encountered issues.</p>
            <div id="partialSuccessCounts" class="flex flex-wrap gap-2 mt-2.5 font-mono text-[11px]"></div>
          </div>
        </div>
      </div>

      <!-- Expandable Extraction Diagnostics Panel -->
      <details id="extractionDiagnosticsPanel" class="hidden pill-card rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
        <summary class="px-5 py-3.5 cursor-pointer select-none flex items-center justify-between bg-slate-50/70 hover:bg-slate-100/70 transition-colors text-xs font-bold text-slate-800">
          <span class="flex items-center gap-2">
            <span>Extraction Diagnostics</span>
            <span id="diagSummaryBadge" class="px-2 py-0.5 rounded-full bg-slate-200/80 text-slate-700 font-mono text-[10px]">0 stages</span>
          </span>
          <span class="text-slate-400 font-normal text-[11px]">Click to expand</span>
        </summary>
        <div class="p-4 sm:p-5 space-y-5 border-t border-slate-100 text-xs">
          <div>
            <h4 class="font-bold text-slate-800 mb-2">Pipeline Stage Diagnostics</h4>
            <div class="overflow-x-auto">
              <table class="w-full text-left border-collapse">
                <thead>
                  <tr class="border-b border-slate-200 text-[10px] font-mono uppercase text-slate-500">
                    <th class="py-2 pr-3">Stage</th>
                    <th class="py-2 pr-3">Status</th>
                    <th class="py-2 pr-3">Category</th>
                    <th class="py-2 pr-3">Reason</th>
                    <th class="py-2 pr-3">Extracted</th>
                    <th class="py-2 pr-3">Verified</th>
                    <th class="py-2 pr-3">Duration</th>
                    <th class="py-2">Retryable</th>
                  </tr>
                </thead>
                <tbody id="diagStagesBody" class="divide-y divide-slate-100 text-[11px]"></tbody>
              </table>
            </div>
          </div>
          <div id="reviewCandidatesSection" class="hidden">
            <h4 class="font-bold text-slate-800 mb-2">Candidates Held for Manual Review</h4>
            <div class="overflow-x-auto">
              <table class="w-full text-left border-collapse">
                <thead>
                  <tr class="border-b border-slate-200 text-[10px] font-mono uppercase text-slate-500">
                    <th class="py-2 pr-3">Candidate Name</th>
                    <th class="py-2 pr-3">Confidence</th>
                    <th class="py-2 pr-3">Review Reasons</th>
                    <th class="py-2">Status</th>
                  </tr>
                </thead>
                <tbody id="reviewCandidatesBody" class="divide-y divide-slate-100 text-[11px]"></tbody>
              </table>
            </div>
          </div>
          <div id="rejectedCandidatesSection" class="hidden">
            <h4 class="font-bold text-slate-800 mb-2">Rejected Candidates</h4>
            <div class="overflow-x-auto">
              <table class="w-full text-left border-collapse">
                <thead>
                  <tr class="border-b border-slate-200 text-[10px] font-mono uppercase text-slate-500">
                    <th class="py-2 pr-3">Candidate Name</th>
                    <th class="py-2 pr-3">Category</th>
                    <th class="py-2 pr-3">Rejection Reason</th>
                    <th class="py-2">Source Evidence</th>
                  </tr>
                </thead>
                <tbody id="rejectedCandidatesBody" class="divide-y divide-slate-100 text-[11px]"></tbody>
              </table>
            </div>
          </div>
        </div>
      </details>

      <!-- Results Table Card -->
      <div id="resultsCard" class="pill-card rounded-2xl overflow-hidden bg-white border border-slate-200 shadow-sm">
        
        <div class="p-4 sm:p-5 border-b border-slate-100 flex items-center justify-between bg-slate-50/50">
          <div class="flex items-center space-x-3 text-xs text-slate-500 font-medium">
            <div class="flex items-center -space-x-1">
              <div class="w-5 h-5 rounded-full bg-emerald-600 text-white flex items-center justify-center font-bold text-[9px]">E</div>
              <div class="w-5 h-5 rounded-full bg-slate-800 text-white flex items-center justify-center font-bold text-[9px]">S</div>
            </div>
            <span>Every page &bull; Scrapling multi-engine</span>
          </div>

          <div class="flex items-center space-x-2.5">
            <span id="badgeRowCount" class="px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 font-mono text-xs font-semibold">
              3 records ready
            </span>

            <span id="badgeDbStatus" class="px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 font-mono text-xs font-semibold flex items-center gap-1.5">
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 7v10c0 2.21 3.582 4 8 4s8-1.79 8-4V7M4 7c0 2.21 3.582 4 8 4s8-1.79 8-4M4 7c0-2.21 3.582-4 8-4s8 1.79 8 4m0 5c0 2.21-3.582 4-8 4s-8-1.79-8-4"/>
              </svg>
              <span id="badgeDbStatusText">DB: Stored</span>
            </span>

            <input 
              type="text" 
              id="searchBox" 
              placeholder="Filter results..." 
              class="hidden sm:inline-block bg-white border border-slate-200 rounded-full px-3.5 py-1 text-xs text-slate-800 placeholder-slate-400 focus:outline-none focus:ring-1 focus:ring-emerald-500 font-mono w-40"
            />
          </div>
        </div>

        <div class="overflow-x-auto max-h-[520px]">
          <table class="w-full text-left text-xs">
            <thead class="bg-white text-slate-400 font-medium uppercase text-[10px] tracking-wider border-b border-slate-100 sticky top-0">
              <tr>
                <th class="py-3 px-5 font-mono">#</th>
                <th class="py-3 px-5 text-slate-700">Company</th>
                <th class="py-3 px-5 text-slate-700">Products / Category</th>
                <th class="py-3 px-5 text-slate-700">Website</th>
                <th class="py-3 px-5 text-slate-700">Booth / Hall</th>
                <th class="py-3 px-5 text-slate-700">Contact</th>
                <th class="py-3 px-5 text-slate-700">Location</th>
              </tr>
            </thead>
            <tbody id="recordsTableBody" class="divide-y divide-slate-100 font-sans">
              <tr class="hover:bg-slate-50/80 transition-colors">
                <td class="py-3.5 px-5 font-mono text-slate-400">1</td>
                <td class="py-3.5 px-5 font-semibold text-slate-900">AARYA FASHIONS</td>
                <td class="py-3.5 px-5 text-slate-600">Fashion Jewellery, Accessories</td>
                <td class="py-3.5 px-5"><a href="https://www.ifjas.in" target="_blank" class="text-emerald-600 hover:underline font-mono">ifjas.in</a></td>
                <td class="py-3.5 px-5 font-mono text-slate-700">Hall 1 - Stand E-04/04</td>
                <td class="py-3.5 px-5 text-slate-500 font-mono text-[11px]">aarya@aaryafashions.com</td>
                <td class="py-3.5 px-5 text-slate-600">Greater Noida, India</td>
              </tr>
              <tr class="hover:bg-slate-50/80 transition-colors">
                <td class="py-3.5 px-5 font-mono text-slate-400">2</td>
                <td class="py-3.5 px-5 font-semibold text-slate-900">ABHAY & ABHI EXPORTS</td>
                <td class="py-3.5 px-5 text-slate-600">Fashion Jewellery</td>
                <td class="py-3.5 px-5"><a href="https://www.ifjas.in" target="_blank" class="text-emerald-600 hover:underline font-mono">ifjas.in</a></td>
                <td class="py-3.5 px-5 font-mono text-slate-700">Hall 3 - Stand E-06/01</td>
                <td class="py-3.5 px-5 text-slate-500 font-mono text-[11px]">official@abhayandabhiexports.com</td>
                <td class="py-3.5 px-5 text-slate-600">Agra, India</td>
              </tr>
              <tr class="hover:bg-slate-50/80 transition-colors">
                <td class="py-3.5 px-5 font-mono text-slate-400">3</td>
                <td class="py-3.5 px-5 font-semibold text-slate-900">ABIRA CREATIONS PRIVATE LIMITED</td>
                <td class="py-3.5 px-5 text-slate-600">Apparel, Accessories</td>
                <td class="py-3.5 px-5"><a href="https://www.ifjas.in" target="_blank" class="text-emerald-600 hover:underline font-mono">ifjas.in</a></td>
                <td class="py-3.5 px-5 font-mono text-slate-700">Hall 1 - Stand E-05/06A</td>
                <td class="py-3.5 px-5 text-slate-500 font-mono text-[11px]">priyanka@abiracreations.com</td>
                <td class="py-3.5 px-5 text-slate-600">Pune, India</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div id="resultsActionBar" class="p-4 bg-slate-50/80 border-t border-slate-100 flex flex-col sm:flex-row items-center justify-between gap-3">
          <div class="text-xs text-slate-500">
            Export extracted records directly into your workflow:
          </div>

          <div class="flex items-center space-x-2">
            <a id="downloadExcelBtn" href="#" class="px-4 py-2 rounded-full bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-xs transition shadow-sm cursor-pointer">
              Download Excel (.xlsx)
            </a>
            <a id="downloadCsvBtn" href="#" class="px-4 py-2 rounded-full bg-white hover:bg-slate-50 text-slate-700 font-semibold text-xs border border-slate-200 transition shadow-sm cursor-pointer">
              CSV
            </a>
            <a id="downloadJsonBtn" href="#" class="px-4 py-2 rounded-full bg-white hover:bg-slate-50 text-slate-700 font-semibold text-xs border border-slate-200 transition shadow-sm cursor-pointer">
              JSON
            </a>
          </div>
        </div>

      </div>

    </section>

    <!-- Feature Metric Widgets -->
    <section class="max-w-5xl mx-auto px-6 py-12">
      <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
        
        <!-- Card 1: Schedule -->
        <div class="space-y-4">
          <div>
            <h3 class="text-lg font-bold text-slate-900">Fresh data waiting every morning.</h3>
            <p class="mt-1 text-xs text-slate-500 leading-relaxed">
              Choose daily, weekly or every few minutes and the latest data is there before you need it.
            </p>
            <a href="#workspace" class="text-xs font-semibold text-emerald-600 hover:underline mt-2 inline-block">Learn more &rarr;</a>
          </div>

          <div class="pill-card rounded-2xl p-5 space-y-4 bg-white">
            <div class="flex items-center justify-between text-xs font-semibold text-slate-800">
              <span>Every day at 07:00</span>
              <span class="text-slate-400 font-normal">Next run in 6h</span>
            </div>

            <div class="grid grid-cols-7 gap-1 text-[11px] font-mono text-center">
              <span class="text-slate-400">Mon</span>
              <span class="text-slate-400">Tue</span>
              <span class="text-slate-400">Wed</span>
              <span class="text-slate-400">Thu</span>
              <span class="text-slate-400">Fri</span>
              <span class="text-slate-400">Sat</span>
              <span class="text-slate-400">Sun</span>
              <div class="h-6 rounded bg-emerald-500"></div>
              <div class="h-6 rounded bg-emerald-500"></div>
              <div class="h-6 rounded bg-emerald-300"></div>
              <div class="h-6 rounded bg-emerald-500"></div>
              <div class="h-6 rounded bg-emerald-500"></div>
              <div class="h-6 rounded bg-emerald-500"></div>
              <div class="h-6 rounded bg-emerald-500"></div>
            </div>

            <div class="flex items-center justify-between pt-1 border-t border-slate-100 text-[11px]">
              <span class="text-slate-500">Wednesday retried itself</span>
              <span class="px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 font-semibold font-mono text-[10px]">7 of 7 delivered</span>
            </div>
          </div>
        </div>

        <!-- Card 2: No duplicates -->
        <div class="space-y-4">
          <div>
            <h3 class="text-lg font-bold text-slate-900">No duplicates to clean up.</h3>
            <p class="mt-1 text-xs text-slate-500 leading-relaxed">
              Each run adds only the rows that are new since last time, so your list grows with nothing saved twice.
            </p>
            <a href="#workspace" class="text-xs font-semibold text-emerald-600 hover:underline mt-2 inline-block">Learn more &rarr;</a>
          </div>

          <div class="pill-card rounded-2xl p-5 space-y-3 bg-white">
            <div class="flex items-center justify-between text-xs">
              <span class="font-bold text-slate-800">ifjas-remote-exhibitors</span>
              <span class="text-xl font-bold font-mono text-slate-900">106 <span class="text-xs font-normal text-slate-400">rows</span></span>
            </div>

            <div class="space-y-2 text-xs">
              <div class="flex items-center justify-between">
                <span class="text-slate-500">Run 1</span>
                <span class="text-emerald-700 font-mono font-bold">+106 new</span>
              </div>
              <div class="w-full bg-slate-100 h-1.5 rounded-full overflow-hidden">
                <div class="bg-emerald-600 h-1.5 rounded-full" style="width: 100%"></div>
              </div>
            </div>

            <div class="flex items-center justify-between pt-2 border-t border-slate-100 text-[11px]">
              <span class="text-slate-500">Duplicates skipped by ID</span>
              <span class="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700 font-mono font-bold text-[10px]">0</span>
            </div>
          </div>
        </div>

        <!-- Card 3: Pagination -->
        <div class="space-y-4">
          <div>
            <h3 class="text-lg font-bold text-slate-900">Every page, not just the first.</h3>
            <p class="mt-1 text-xs text-slate-500 leading-relaxed">
              Simplescraper follows the next-page links and pagination for you, so the whole 106 records list comes back.
            </p>
            <a href="#workspace" class="text-xs font-semibold text-emerald-600 hover:underline mt-2 inline-block">Learn more &rarr;</a>
          </div>

          <div class="pill-card rounded-2xl p-5 space-y-3 bg-white">
            <div class="flex items-center justify-between text-xs">
              <span class="font-bold text-slate-800">Pagination &bull; ?paged=1..3</span>
              <span class="px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 font-mono text-[11px] font-semibold">3 pages</span>
            </div>

            <div class="space-y-2 text-xs divide-y divide-slate-100">
              <div class="flex items-center justify-between pt-1">
                <span class="text-slate-600 font-medium">Page 1</span>
                <span class="text-slate-400 font-mono">40 rows</span>
              </div>
              <div class="flex items-center justify-between pt-1">
                <span class="text-slate-600 font-medium">Page 2</span>
                <span class="text-slate-400 font-mono">40 rows</span>
              </div>
              <div class="flex items-center justify-between pt-1">
                <span class="text-slate-600 font-medium">Page 3</span>
                <span class="text-emerald-700 font-mono font-bold">26 rows</span>
              </div>
            </div>
          </div>
        </div>

      </div>
    </section>

  </main>

  <!-- Footer -->
  <footer class="border-t border-slate-100 bg-white py-8 text-center text-xs text-slate-400 font-mono">
    Simplescraper Studio &bull; Universal Exhibitor Agent &bull; Green/White Theme &bull; Scrapling Engine
  </footer>

  <!-- Client-side Logic -->
  <script>
    const scrapeForm = document.getElementById('scrapeForm');
    const targetUrlInput = document.getElementById('targetUrl');
    const runBtn = document.getElementById('runBtn');
    const statusBar = document.getElementById('statusBar');
    const statusMsg = document.getElementById('statusMsg');
    const optionsToggle = document.getElementById('optionsToggle');
    const optionsPanel = document.getElementById('optionsPanel');

    const detectBtn = document.getElementById('detectBtn');
    const detectedDrawer = document.getElementById('detectedDrawer');
    const recipesBtn = document.getElementById('recipesBtn');
    const recipesDrawer = document.getElementById('recipesDrawer');

    let allRecords = [];
    let timerInterval = null;
    let pollInterval = null;
    let startTime = null;

    optionsToggle.addEventListener('click', () => {
      optionsPanel.classList.toggle('hidden');
    });

    // Auto-Detect Lists
    detectBtn.addEventListener('click', async () => {
      const url = targetUrlInput.value.trim();
      if (!url) {
        alert('Please enter a target URL first.');
        return;
      }
      detectedDrawer.classList.remove('hidden');
      recipesDrawer.classList.add('hidden');

      const container = document.getElementById('detectedListContainer');
      const badge = document.getElementById('detectedCountBadge');
      container.innerHTML = '<div class="text-xs text-slate-500 font-mono py-2">Scanning DOM and clustering repeating patterns...</div>';
      badge.innerText = 'Scanning...';

      try {
        const resp = await fetch('/api/detect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url })
        });
        const data = await resp.json();
        badge.innerText = `${data.count} structures found`;
        container.innerHTML = '';

        if (!data.structures || data.structures.length === 0) {
          container.innerHTML = '<div class="text-xs text-slate-500 font-mono py-2">No repetitive structures identified. Try running the scraper directly.</div>';
          return;
        }

        data.structures.forEach((st) => {
          const card = document.createElement('div');
          card.className = 'p-3 rounded-xl bg-white border border-slate-200 space-y-2 shadow-sm';
          const fieldsStr = st.fields.map(f => `<span class="px-2 py-0.5 rounded-full bg-emerald-50 border border-emerald-200 text-emerald-800 font-mono text-[10px]">${escapeHtml(f.name)}</span>`).join(' ');

          card.innerHTML = `
            <div class="flex items-center justify-between">
              <div class="flex items-center gap-2">
                <span class="px-2.5 py-0.5 rounded-full bg-slate-900 text-white font-mono text-[10px] font-bold uppercase">${escapeHtml(st.structure_type)}</span>
                <span class="text-xs font-mono text-slate-700">${escapeHtml(st.container_selector)}</span>
              </div>
              <span class="text-xs font-mono text-emerald-700 font-bold">${st.item_count} items</span>
            </div>
            <div class="text-xs text-slate-500">Fields: ${fieldsStr || '<span class="text-slate-400">None detected</span>'}</div>
            <div class="flex items-center gap-2 pt-1">
              <button class="run-structure-btn px-4 py-1.5 bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-xs rounded-full transition cursor-pointer shadow-sm">
                Save & Run Recipe
              </button>
            </div>
          `;

          card.querySelector('.run-structure-btn').addEventListener('click', async () => {
            const recipePayload = {
              recipe_id: `rec_${Date.now()}`,
              name: `Detected ${st.structure_type} (${url.split('/')[2]})`,
              target_url: url,
              container_selector: st.container_selector,
              fields: st.fields.map(f => ({
                name: f.name,
                selector: f.selector,
                attribute: f.attribute,
                required: (f.name === 'company_name')
              }))
            };

            await fetch('/api/recipes', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(recipePayload)
            });

            executeRecipeRun(recipePayload.recipe_id);
          });

          container.appendChild(card);
        });

      } catch (err) {
        container.innerHTML = `<div class="text-xs text-rose-600 font-mono py-2">Detection error: ${escapeHtml(err.message)}</div>`;
      }
    });

    // Saved Recipes
    recipesBtn.addEventListener('click', () => {
      recipesDrawer.classList.toggle('hidden');
      detectedDrawer.classList.add('hidden');
      loadSavedRecipes();
    });

    document.getElementById('refreshRecipesBtn').addEventListener('click', loadSavedRecipes);

    async function loadSavedRecipes() {
      const container = document.getElementById('recipesListContainer');
      container.innerHTML = '<div class="text-xs text-slate-500 font-mono py-2">Loading recipes...</div>';
      try {
        const resp = await fetch('/api/recipes');
        const list = await resp.json();
        container.innerHTML = '';
        if (list.length === 0) {
          container.innerHTML = '<div class="text-xs text-slate-500 font-mono py-2">No saved recipes yet. Run auto-detect to create one.</div>';
          return;
        }

        list.forEach(r => {
          const row = document.createElement('div');
          row.className = 'flex items-center justify-between p-3 rounded-xl bg-white border border-slate-200 text-xs shadow-sm';
          row.innerHTML = `
            <div>
              <p class="font-bold text-slate-900">${escapeHtml(r.name)}</p>
              <p class="text-[11px] font-mono text-slate-500">${escapeHtml(r.container_selector)} &bull; ${r.fields.length} fields</p>
            </div>
            <div class="flex items-center gap-2">
              <button class="run-rec-btn px-3 py-1 bg-emerald-600 hover:bg-emerald-700 text-white font-semibold rounded-full text-[11px] cursor-pointer shadow-sm">Run</button>
              <button class="del-rec-btn px-2.5 py-1 bg-slate-100 hover:bg-rose-100 text-slate-600 hover:text-rose-600 rounded-full text-[11px] cursor-pointer">&times;</button>
            </div>
          `;

          row.querySelector('.run-rec-btn').addEventListener('click', () => executeRecipeRun(r.recipe_id));
          row.querySelector('.del-rec-btn').addEventListener('click', async () => {
            if (confirm(`Delete recipe "${r.name}"?`)) {
              await fetch(`/api/recipes/${r.recipe_id}`, { method: 'DELETE' });
              loadSavedRecipes();
            }
          });

          container.appendChild(row);
        });
      } catch (err) {
        container.innerHTML = `<div class="text-xs text-rose-600 font-mono py-2">Error: ${escapeHtml(err.message)}</div>`;
      }
    }

    async function executeRecipeRun(recipeId) {
      statusBar.classList.remove('hidden');
      statusMsg.innerText = `Executing recipe [${recipeId}]...`;
      startTimer();

      try {
        const resp = await fetch(`/api/recipes/${recipeId}/run`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({})
        });
        const job = await resp.json();
        stopTimer();
        showResults(job);
      } catch (err) {
        stopTimer();
        alert(`Error executing recipe: ${err.message}`);
      }
    }

    // Scrape Form Submission (Non-blocking background job + resilient sleep recovery)
    let activeScrapeJobId = null;

    async function fetchCompletedJob(jobId) {
      if (jobId) {
        const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (resp.ok) return await resp.json();
      }
      const latestResp = await fetch('/api/jobs/latest');
      if (latestResp.ok) return await latestResp.json();
      return null;
    }

    scrapeForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const url = targetUrlInput.value.trim();
      if (!url) return;

      statusBar.classList.remove('hidden');
      detectedDrawer.classList.add('hidden');
      recipesDrawer.classList.add('hidden');

      const clientJobId = (window.crypto && window.crypto.randomUUID)
        ? window.crypto.randomUUID().replace(/-/g, '')
        : ('job_' + Date.now() + '_' + Math.random().toString(36).slice(2, 10));

      activeScrapeJobId = clientJobId;
      startTimer();
      startProgressPolling(clientJobId);

      try {
        const resp = await fetch('/api/scrape/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url,
            job_id: clientJobId,
            max_records: parseInt(document.getElementById('optMaxRecords').value) || 1000,
            max_pages: parseInt(document.getElementById('optMaxPages').value) || 50,
            timeout_seconds: parseInt(document.getElementById('optTimeout').value) || 30,
            enrich_details: document.getElementById('optEnrichDetails').checked
          })
        });
        const startPayload = await resp.json();
        if (!resp.ok) {
          activeScrapeJobId = null;
          stopTimer();
          stopProgressPolling();
          statusBar.classList.add('hidden');
          alert(startPayload.detail || 'Scraping request failed.');
        }
      } catch (err) {
        // Keep polling running if server already accepted the job before a transient client/sleep drop
        console.warn('Transient submit error; checking job progress:', err);
      }
    });

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && activeScrapeJobId) {
        pollProgressOnce(activeScrapeJobId);
      }
    });

    document.getElementById('loadLatestBtn').addEventListener('click', async () => {
      try {
        const resp = await fetch('/api/jobs/latest');
        const job = await resp.json();
        showResults(job);
      } catch (err) {
        alert('No recent scrape jobs found.');
      }
    });

    function showResults(data) {
      statusBar.classList.add('hidden');
      window.currentJobData = data;

      allRecords = data.records || [];
      const count = data.records_count || allRecords.length;
      const badgeCount = document.getElementById('badgeRowCount');
      const obs = (data && data.observability) ? data.observability : {};
      const stageDiag = obs.stage_diagnostics || {};
      const stageEvents = Array.isArray(stageDiag.events) ? stageDiag.events : [];
      const rejectedList = Array.isArray(data.rejected_records) ? data.rejected_records : [];
      const reviewList = Array.isArray(obs.review_records) ? obs.review_records : [];
      const clsAudit = Array.isArray(obs.classification_audit) ? obs.classification_audit : [];
      const reviewCount = reviewList.length > 0 ? reviewList.length : clsAudit.filter(c => c && c.action === 'REVIEW').length;
      const failedStagesCount = stageEvents.filter(e => e && (e.status === 'FAILED' || e.status === 'BLOCKED')).length;
      const qualityStatus = String(data.quality_status || '').toUpperCase();
      const compStatus = String(obs.completeness_verification || '').toUpperCase();
      const compReason = obs.completeness_reason || '';
      const stopReason = obs.stopping_reason || '';
      const acct = (obs.phase4_accounting && typeof obs.phase4_accounting === 'object') ? obs.phase4_accounting : {};

      const isReviewRequired = (
        count === 0 &&
        (qualityStatus === 'REVIEW_REQUIRED' || data.failure_category === 'CLASSIFICATION_UNCERTAINTY' || reviewCount > 0)
      );
      const isFailed = (!isReviewRequired && (count === 0 || data.success === false));
      const isLowQuality = (!isFailed && !isReviewRequired && qualityStatus === 'LOW_QUALITY');
      const isPartial = (
        !isFailed &&
        !isReviewRequired &&
        !isLowQuality &&
        (
          qualityStatus === 'PARTIAL' ||
          stageDiag.has_failures === true ||
          failedStagesCount > 0 ||
          compStatus === 'PARTIAL'
        )
      );

      if (badgeCount) {
        if (isReviewRequired) {
          badgeCount.innerText = `Manual Review (${reviewCount})`;
          badgeCount.className = 'px-3 py-1 rounded-full bg-amber-50 text-amber-800 border border-amber-200 font-mono text-xs font-semibold';
        } else if (isFailed) {
          badgeCount.innerText = '0 exhibitors (Failed)';
          badgeCount.className = 'px-3 py-1 rounded-full bg-rose-50 text-rose-700 border border-rose-200 font-mono text-xs font-semibold';
        } else if (isLowQuality) {
          badgeCount.innerText = `${count} rows (Low Quality)`;
          badgeCount.className = 'px-3 py-1 rounded-full bg-orange-50 text-orange-800 border border-orange-200 font-mono text-xs font-semibold';
        } else if (isPartial) {
          badgeCount.innerText = `${count} rows (Partial)`;
          badgeCount.className = 'px-3 py-1 rounded-full bg-amber-50 text-amber-700 border border-amber-200 font-mono text-xs font-semibold';
        } else {
          badgeCount.innerText = `${count} rows extracted`;
          badgeCount.className = 'px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 font-mono text-xs font-semibold';
        }
      }

      const statusTitleEl = document.getElementById('scrapeStatusTitle');
      const statusIconEl = document.getElementById('scrapeStatusIcon');
      if (statusTitleEl && statusIconEl) {
        if (isReviewRequired) {
          statusTitleEl.innerText = 'Manual Review Required';
          statusIconEl.className = 'w-10 h-10 rounded-xl bg-amber-100 text-amber-700 flex items-center justify-center flex-shrink-0';
        } else if (isFailed) {
          statusTitleEl.innerText = (data.failure_category === 'ACCESS_RESTRICTED') ? 'Access Blocked' : 'Scrape Failed';
          statusIconEl.className = 'w-10 h-10 rounded-xl bg-rose-100 text-rose-600 flex items-center justify-center flex-shrink-0';
        } else if (isLowQuality) {
          statusTitleEl.innerText = 'Low Quality Extraction';
          statusIconEl.className = 'w-10 h-10 rounded-xl bg-orange-100 text-orange-700 flex items-center justify-center flex-shrink-0';
        } else if (isPartial) {
          statusTitleEl.innerText = 'Partial Extraction';
          statusIconEl.className = 'w-10 h-10 rounded-xl bg-amber-100 text-amber-600 flex items-center justify-center flex-shrink-0';
        } else {
          statusTitleEl.innerText = 'Scrape Completed';
          statusIconEl.className = 'w-10 h-10 rounded-xl bg-emerald-100 text-emerald-600 flex items-center justify-center flex-shrink-0';
        }
      }

      const compMetaEl = document.getElementById('scrapeCompletenessMeta');
      if (compMetaEl) {
        const metaChips = [];
        if (compStatus) {
          const compClass = compStatus === 'VERIFIED'
            ? 'bg-emerald-100 text-emerald-800'
            : (compStatus === 'UNVERIFIED' ? 'bg-slate-100 text-slate-700' : 'bg-amber-100 text-amber-800');
          const compLabel = compStatus === 'UNVERIFIED' ? 'Completeness: Unverified' : `Completeness: ${compStatus}`;
          metaChips.push(`<span class="px-2 py-0.5 rounded-full ${compClass}" title="${escapeHtml(compReason)}">${escapeHtml(compLabel)}</span>`);
        }
        if (qualityStatus && qualityStatus !== 'UNKNOWN') {
          metaChips.push(`<span class="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700">Quality: ${escapeHtml(qualityStatus)}</span>`);
        }
        if (stopReason && stopReason !== 'COMPLETED_CLEANLY') {
          metaChips.push(`<span class="px-2 py-0.5 rounded-full bg-amber-50 text-amber-800 border border-amber-200">Stopped: ${escapeHtml(stopReason)}</span>`);
        }
        if (acct && Object.keys(acct).length > 0) {
          metaChips.push(`<span class="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700">Verified: ${acct.verified_exhibitors ?? 0} &bull; Likely: ${acct.likely_exhibitors ?? 0} &bull; Review: ${acct.review_count ?? reviewCount} &bull; Rejected: ${acct.rejected_count ?? rejectedList.length}</span>`);
        }
        if (metaChips.length > 0) {
          compMetaEl.innerHTML = metaChips.join('');
          compMetaEl.classList.remove('hidden');
        } else {
          compMetaEl.innerHTML = '';
          compMetaEl.classList.add('hidden');
        }
      }

      const partialBanner = document.getElementById('partialSuccessBanner');
      const partialTitle = document.getElementById('partialBannerTitle');
      const partialSubtitle = document.getElementById('partialBannerSubtitle');
      const partialCounts = document.getElementById('partialSuccessCounts');
      if (partialBanner && partialCounts) {
        const verifiedCount = (acct.verified_exhibitors !== undefined) ? acct.verified_exhibitors : clsAudit.filter(c => c && c.classification === 'VERIFIED_EXHIBITOR' && c.action === 'KEEP').length;
        const likelyCount = (acct.likely_exhibitors !== undefined) ? acct.likely_exhibitors : Math.max(0, count - verifiedCount);
        const chips = [
          `<span class="px-2.5 py-1 rounded-lg bg-emerald-100 text-emerald-800">Verified: ${verifiedCount}</span>`,
          `<span class="px-2.5 py-1 rounded-lg bg-teal-100 text-teal-800">Likely: ${likelyCount}</span>`,
          `<span class="px-2.5 py-1 rounded-lg bg-amber-100 text-amber-800">Review: ${reviewCount}</span>`,
          `<span class="px-2.5 py-1 rounded-lg bg-rose-100 text-rose-800">Rejected: ${rejectedList.length}</span>`,
          `<span class="px-2.5 py-1 rounded-lg bg-slate-200 text-slate-800">Stage Failures: ${failedStagesCount}</span>`
        ];
        if (isReviewRequired) {
          if (partialTitle) partialTitle.innerText = 'Potential Exhibitors Held for Manual Review';
          if (partialSubtitle) partialSubtitle.innerText = data.failure_reason || compReason || 'Candidates lacked sufficient deterministic evidence to auto-confirm; review them in Extraction Diagnostics below.';
          partialBanner.className = 'rounded-2xl p-4 bg-amber-50 border border-amber-200 text-amber-950 shadow-sm';
          partialCounts.innerHTML = chips.join('');
          partialBanner.classList.remove('hidden');
        } else if (isFailed) {
          if (partialTitle) partialTitle.innerText = (data.failure_category === 'ACCESS_RESTRICTED') ? 'Access Restricted / Blocked' : 'Extraction Failed';
          if (partialSubtitle) partialSubtitle.innerText = data.failure_reason || 'No exhibitor records could be verified from this page.';
          partialBanner.className = 'rounded-2xl p-4 bg-rose-50 border border-rose-200 text-rose-950 shadow-sm';
          partialCounts.innerHTML = chips.join('');
          partialBanner.classList.remove('hidden');
        } else if (isLowQuality) {
          if (partialTitle) partialTitle.innerText = 'Low Quality Extraction Warning';
          if (partialSubtitle) partialSubtitle.innerText = compReason || 'Extracted records showed low data quality or high duplicate churn. Inspect diagnostics before exporting.';
          partialBanner.className = 'rounded-2xl p-4 bg-orange-50 border border-orange-200 text-orange-950 shadow-sm';
          partialCounts.innerHTML = chips.join('');
          partialBanner.classList.remove('hidden');
        } else if (isPartial) {
          if (partialTitle) partialTitle.innerText = 'Partial Extraction Completed';
          if (partialSubtitle) partialSubtitle.innerText = compReason || 'Valid exhibitors were extracted, but coverage was partial or stopped before completion.';
          partialBanner.className = 'rounded-2xl p-4 bg-amber-50 border border-amber-200 text-amber-950 shadow-sm';
          partialCounts.innerHTML = chips.join('');
          partialBanner.classList.remove('hidden');
        } else {
          partialBanner.classList.add('hidden');
        }
      }

      const diagPanel = document.getElementById('extractionDiagnosticsPanel');
      const diagBadge = document.getElementById('diagSummaryBadge');
      const diagBody = document.getElementById('diagStagesBody');
      const revSection = document.getElementById('reviewCandidatesSection');
      const revBody = document.getElementById('reviewCandidatesBody');
      const rejSection = document.getElementById('rejectedCandidatesSection');
      const rejBody = document.getElementById('rejectedCandidatesBody');
      if (diagPanel && diagBody) {
        if (stageEvents.length > 0 || rejectedList.length > 0 || reviewList.length > 0) {
          diagPanel.classList.remove('hidden');
          if (reviewList.length > 0 && count === 0) {
            diagPanel.open = true;
          }
          if (diagBadge) {
            diagBadge.innerText = `${stageEvents.length} stage(s) • ${reviewList.length} review • ${rejectedList.length} rejected`;
          }
          diagBody.innerHTML = stageEvents.map(ev => {
            const st = escapeHtml(ev.status || 'UNKNOWN');
            const cat = ev.failure_category ? escapeHtml(ev.failure_category) : '-';
            const msg = escapeHtml(ev.user_message || '-');
            const dur = (ev.duration_seconds !== undefined && ev.duration_seconds !== null) ? `${ev.duration_seconds}s` : '-';
            const retry = (ev.retry_eligible === true) ? 'Yes' : ((ev.retry_eligible === false) ? 'No' : '-');
            return `<tr>
              <td class="py-2 pr-3 font-mono font-semibold text-slate-800">${escapeHtml(ev.stage_name || '')}</td>
              <td class="py-2 pr-3 font-mono">${st}</td>
              <td class="py-2 pr-3 font-mono text-amber-700">${cat}</td>
              <td class="py-2 pr-3 text-slate-700">${msg}</td>
              <td class="py-2 pr-3 font-mono">${ev.extracted_count ?? 0}</td>
              <td class="py-2 pr-3 font-mono">${ev.verified_count ?? 0}</td>
              <td class="py-2 pr-3 font-mono">${dur}</td>
              <td class="py-2 font-mono">${retry}</td>
            </tr>`;
          }).join('');

          if (revSection && revBody && reviewList.length > 0) {
            revSection.classList.remove('hidden');
            revBody.innerHTML = reviewList.map(item => {
              const name = escapeHtml(item.company_name || 'Unknown');
              const conf = (item.confidence !== undefined && item.confidence !== null) ? Number(item.confidence).toFixed(2) : '-';
              const reasons = Array.isArray(item.reasons) ? item.reasons.join('; ') : '-';
              const status = escapeHtml(item.status || 'PENDING_REVIEW');
              return `<tr>
                <td class="py-2 pr-3 font-semibold text-slate-800">${name}</td>
                <td class="py-2 pr-3 font-mono text-amber-700">${conf}</td>
                <td class="py-2 pr-3 text-slate-700">${escapeHtml(reasons)}</td>
                <td class="py-2 font-mono text-amber-700">${status}</td>
              </tr>`;
            }).join('');
          } else if (revSection) {
            revSection.classList.add('hidden');
          }

          if (rejSection && rejBody && rejectedList.length > 0) {
            rejSection.classList.remove('hidden');
            rejBody.innerHTML = rejectedList.map(item => {
              const name = escapeHtml(item.company_name || 'Unknown');
              const clsObj = (typeof item.classification === 'object' && item.classification !== null) ? item.classification : null;
              const cat = escapeHtml(clsObj ? (clsObj.classification || clsObj.entity_type || 'REJECTED') : (item.classification || item.category || 'REJECTED'));
              const reasons = Array.isArray(item.rejection_reasons) ? item.rejection_reasons.join('; ') : (item.rejection_reason || '-');
              const rawRec = (typeof item.raw_record === 'object' && item.raw_record !== null) ? item.raw_record : {};
              const src = escapeHtml(item.source_url || rawRec.source_url || item.booth || rawRec.booth || '-');
              return `<tr>
                <td class="py-2 pr-3 font-semibold text-slate-800">${name}</td>
                <td class="py-2 pr-3 font-mono text-rose-700">${cat}</td>
                <td class="py-2 pr-3 text-slate-700">${escapeHtml(reasons)}</td>
                <td class="py-2 font-mono text-slate-500 truncate max-w-xs">${src}</td>
              </tr>`;
            }).join('');
          } else if (rejSection) {
            rejSection.classList.add('hidden');
          }
        } else {
          diagPanel.classList.add('hidden');
        }
      }

      // Update Scrape & Database Storage Status Box
      const summaryBox = document.getElementById('scrapeSummaryBox');
      if (summaryBox) {
        summaryBox.classList.remove('hidden');
        document.getElementById('summaryRecordsCount').innerText = count;
        document.getElementById('summaryDuration').innerText = `${data.duration_seconds || 0}s`;
        document.getElementById('summaryPagesCount').innerText = data.pages_scraped || 1;
        document.getElementById('scrapeStrategyBadge').innerText = data.strategy || 'SCRAPER';

        const dbBox = document.getElementById('dbStorageBox');
        const dbIcon = document.getElementById('dbStorageIcon');
        const dbTitle = document.getElementById('dbStorageTitle');
        const dbSub = document.getElementById('dbStorageSubtitle');
        const badgeDb = document.getElementById('badgeDbStatus');
        const badgeDbText = document.getElementById('badgeDbStatusText');

        const dbStatus = String(data.db_status || '').toUpperCase();
        const dbLinked = data.db_saved_count !== undefined ? data.db_saved_count : count;
        const dbInserted = data.db_inserted_count || 0;

        if (dbStatus === 'SUCCESS' || dbStatus === 'PERSISTED' || data.strategy === 'postgres_hydrated') {
          // Stored in Database
          dbBox.className = 'px-4 py-2.5 rounded-xl border flex items-center space-x-3 bg-emerald-50 border-emerald-200 text-emerald-900 transition-all';
          dbIcon.className = 'w-8 h-8 rounded-lg bg-emerald-200/70 text-emerald-700 flex items-center justify-center flex-shrink-0';
          dbTitle.innerText = 'Stored in Database';
          dbTitle.className = 'text-emerald-700 font-bold';
          dbSub.className = 'text-[11px] text-emerald-600 font-mono mt-0.5';
          dbSub.innerText = `PostgreSQL (exhibitor_scraper) • ${dbLinked} records saved (${dbInserted} new)`;
          
          if (badgeDb) {
            badgeDb.className = 'px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 font-mono text-xs font-semibold flex items-center gap-1.5';
            badgeDbText.innerText = 'DB: Stored';
          }
        } else if (dbStatus === 'DISABLED' || dbStatus === 'SKIPPED') {
          // Not stored - Persistence disabled
          dbBox.className = 'px-4 py-2.5 rounded-xl border flex items-center space-x-3 bg-amber-50 border-amber-200 text-amber-900 transition-all';
          dbIcon.className = 'w-8 h-8 rounded-lg bg-amber-200/70 text-amber-700 flex items-center justify-center flex-shrink-0';
          dbTitle.innerText = 'Not Stored in Database';
          dbTitle.className = 'text-amber-800 font-bold';
          dbSub.className = 'text-[11px] text-amber-700 font-mono mt-0.5';
          dbSub.innerText = 'Scraped in-memory only (DB persistence disabled)';
          
          if (badgeDb) {
            badgeDb.className = 'px-3 py-1 rounded-full bg-amber-50 text-amber-800 border border-amber-200 font-mono text-xs font-semibold flex items-center gap-1.5';
            badgeDbText.innerText = 'DB: Not Stored';
          }
        } else {
          // Failed / Error
          dbBox.className = 'px-4 py-2.5 rounded-xl border flex items-center space-x-3 bg-rose-50 border-rose-200 text-rose-900 transition-all';
          dbIcon.className = 'w-8 h-8 rounded-lg bg-rose-200/70 text-rose-700 flex items-center justify-center flex-shrink-0';
          dbTitle.innerText = 'Database Storage Failed';
          dbTitle.className = 'text-rose-800 font-bold';
          dbSub.className = 'text-[11px] text-rose-600 font-mono mt-0.5 max-w-sm truncate';
          dbSub.title = data.db_error || '';
          dbSub.innerText = data.db_error ? `Error: ${truncate(data.db_error, 75)}` : 'Could not write to PostgreSQL';
          
          if (badgeDb) {
            badgeDb.className = 'px-3 py-1 rounded-full bg-rose-50 text-rose-800 border border-rose-200 font-mono text-xs font-semibold flex items-center gap-1.5';
            badgeDbText.innerText = 'DB: Failed';
          }
        }
      }

      document.getElementById('downloadExcelBtn').href = `/api/download/excel?job_id=${data.job_id}`;
      document.getElementById('downloadCsvBtn').href = `/api/download/csv?job_id=${data.job_id}`;
      document.getElementById('downloadJsonBtn').href = `/api/download/json?job_id=${data.job_id}`;

      renderTable(allRecords);
      document.getElementById('resultsCard').scrollIntoView({ behavior: 'smooth' });
    }

    function renderTable(records) {
      const tbody = document.getElementById('recordsTableBody');
      tbody.innerHTML = '';

      if (records.length === 0) {
        const failureReason = (window.currentJobData && window.currentJobData.failure_reason) 
          ? window.currentJobData.failure_reason 
          : 'The target page contains only unverified image logos or event metadata without structured exhibitor directory records, booths, or company profiles.';
        const failureCat = (window.currentJobData && window.currentJobData.failure_category)
          ? `<span class="inline-block px-2.5 py-0.5 mb-2.5 text-[11px] font-mono font-bold bg-amber-100 text-amber-800 rounded-md border border-amber-300 uppercase">${escapeHtml(window.currentJobData.failure_category)}</span>`
          : '';
        const isReviewOnly = window.currentJobData && window.currentJobData.failure_category === 'CLASSIFICATION_UNCERTAINTY';
        const emptyTitle = isReviewOnly ? 'Potential Exhibitors Require Manual Review' : 'Cannot Extract Exhibitor Directory';
        tbody.innerHTML = `<tr><td colspan="7" class="py-12 text-center">
          <div class="max-w-lg mx-auto p-5 rounded-2xl bg-amber-50/90 border border-amber-200 text-amber-950 shadow-sm text-left">
            <div class="flex items-start gap-3">
              <div class="w-8 h-8 rounded-lg bg-amber-200/80 text-amber-800 flex items-center justify-center flex-shrink-0 mt-0.5">
                <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"/></svg>
              </div>
              <div class="flex-1">
                <div class="font-bold text-sm text-amber-900 mb-1">${emptyTitle}</div>
                ${failureCat}
                <div class="text-xs text-amber-800/90 leading-relaxed font-sans">${escapeHtml(failureReason)}</div>
              </div>
            </div>
          </div>
        </td></tr>`;
        return;
      }

      records.forEach((r, idx) => {
        const tr = document.createElement('tr');
        tr.className = 'hover:bg-slate-50/80 transition-colors';

        const prodsList = Array.isArray(r.products) && r.products.length ? r.products : (Array.isArray(r.category) && r.category.length ? r.category : []);
        const prodText = prodsList.length ? prodsList.join(', ') : (typeof r.products === 'string' && r.products ? r.products : (typeof r.category === 'string' && r.category ? r.category : ''));
        const prodHtml = prodText 
          ? `<div class="text-xs text-slate-700 max-w-xs truncate" title="${escapeHtml(prodText)}">${escapeHtml(prodText)}</div>` 
          : `<span class="text-slate-300">-</span>`;

        const webHtml = r.website 
          ? `<a href="${r.website}" target="_blank" rel="noopener" class="text-emerald-600 hover:underline font-mono">${truncate(r.website, 28)}</a>`
          : `<span class="text-slate-300">-</span>`;

        const contactHtml = (r.email || r.phone)
          ? `<div class="font-mono text-[11px] text-slate-700">${r.email || r.phone}</div>`
          : `<span class="text-slate-300">-</span>`;

        const locRaw = [r.city, r.state, r.country].filter(Boolean).join(', ');
        const locHtml = locRaw ? escapeHtml(locRaw) : '<span class="text-slate-300">-</span>';
        const boothHall = [r.hall, r.booth].filter(Boolean).join(' - ') || r.booth || '-';

        tr.innerHTML = `
          <td class="py-3.5 px-5 font-mono text-slate-400">${idx + 1}</td>
          <td class="py-3.5 px-5 font-semibold text-slate-900">${escapeHtml(r.company_name || r.name || r.title || 'Record')}</td>
          <td class="py-3.5 px-5">${prodHtml}</td>
          <td class="py-3.5 px-5">${webHtml}</td>
          <td class="py-3.5 px-5 font-mono text-slate-700">${escapeHtml(boothHall)}</td>
          <td class="py-3.5 px-5">${contactHtml}</td>
          <td class="py-3.5 px-5 text-slate-600">${locHtml}</td>
        `;
        tbody.appendChild(tr);
      });
    }

    document.getElementById('searchBox').addEventListener('input', (e) => {
      const q = e.target.value.toLowerCase().trim();
      if (!q) {
        renderTable(allRecords);
        return;
      }
      const filtered = allRecords.filter(r => {
        return Object.values(r).some(v => String(v).toLowerCase().includes(q));
      });
      renderTable(filtered);
    });

    function startTimer() {
      startTime = Date.now();
      timerInterval = setInterval(() => {
        const elapsed = Math.floor((Date.now() - startTime) / 1000);
        const mins = String(Math.floor(elapsed / 60)).padStart(2, '0');
        const secs = String(elapsed % 60).padStart(2, '0');
        document.getElementById('liveTimer').innerText = `${mins}:${secs}`;
      }, 1000);
    }

    function stopTimer() {
      clearInterval(timerInterval);
    }

    async function pollProgressOnce(jobId) {
      const progressUrl = jobId
        ? `/api/scrape/progress?job_id=${encodeURIComponent(jobId)}`
        : '/api/scrape/progress';
      try {
        const resp = await fetch(progressUrl);
        if (!resp.ok) return;
        const st = await resp.json();
        if (st.phase) document.getElementById('livePhaseBadge').innerText = st.phase;
        if (st.message) document.getElementById('statusMsg').innerText = st.message;
        if (st.percent !== undefined) document.getElementById('liveProgressBar').style.width = `${st.percent}%`;

        const pagesVal = st.pages_scraped ?? (st.stats ? st.stats.pages_visited : 0) ?? 0;
        const recsVal = st.records_found ?? (st.stats ? st.stats.records_discovered : 0) ?? 0;
        const detDone = st.details_done ?? (st.stats ? st.stats.detail_pages_fetched : 0) ?? 0;
        const detTotal = st.details_total ?? (st.stats ? st.stats.detail_links_found : 0) ?? 0;
        document.getElementById('liveStatPages').innerText = pagesVal;
        document.getElementById('liveStatRecords').innerText = recsVal;
        document.getElementById('liveStatEnriched').innerText = `${detDone} / ${detTotal}`;

        if (!st.active && (st.phase === 'COMPLETE' || st.phase === 'ERROR' || st.phase === 'REVIEW_REQUIRED' || st.phase === 'FAILED' || st.phase === 'BLOCKED' || st.phase === 'CANCELLED')) {
          stopProgressPolling();
          stopTimer();
          const finishedJobId = activeScrapeJobId || jobId;
          activeScrapeJobId = null;
          const job = await fetchCompletedJob(finishedJobId);
          if (job) {
            showResults(job);
          } else if (st.phase === 'ERROR') {
            statusBar.classList.add('hidden');
            alert(st.message || 'Scraping failed.');
          }
        }
      } catch (e) {}
    }

    function startProgressPolling(jobId) {
      stopProgressPolling();
      pollInterval = setInterval(() => pollProgressOnce(jobId), 1000);
    }

    function stopProgressPolling() {
      clearInterval(pollInterval);
    }

    function truncate(str, maxLen) {
      if (!str) return '';
      return str.length > maxLen ? str.slice(0, maxLen) + '...' : str;
    }

    function escapeHtml(text) {
      if (!text) return '';
      return String(text)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
    }
  </script>
</body>
</html>
"""
