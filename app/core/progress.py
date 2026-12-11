"""
Central thread-safe, job-scoped progress tracking and live status reporting
for Universal Exhibitor Agent.
Enables isolated concurrent job progress updates while preserving backward-compatible
no-argument callers via the "default" job key.
"""

import threading
import time
from typing import Any, Dict, Optional

DEFAULT_JOB_ID = "default"
MAX_TRACKED_JOBS = 200


def _make_initial_state(job_id: str) -> Dict[str, Any]:
    return {
        "job_id": job_id,
        "active": False,
        "phase": "IDLE",
        "message": "Ready to scrape",
        "pages_scraped": 0,
        "records_found": 0,
        "details_done": 0,
        "details_total": 0,
        "percent": 0,
        "start_time": None,
        "elapsed_seconds": 0,
        "recent_logs": [],
    }


class ProgressTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._cancelled_jobs: set[str] = set()
        self._states: Dict[str, Dict[str, Any]] = {
            DEFAULT_JOB_ID: _make_initial_state(DEFAULT_JOB_ID)
        }
        self._latest_job_id: str = DEFAULT_JOB_ID

    def request_shutdown(self) -> None:
        """Signal all in-flight scrape jobs to stop cooperatively (e.g. on Ctrl+C)."""
        self._shutdown_event.set()

    def reset_shutdown(self) -> None:
        """Clear global shutdown flag (useful for server restarts or tests)."""
        self._shutdown_event.clear()

    def cancel_job(self, job_id: str) -> None:
        """Request cooperative cancellation for a specific job_id."""
        if not job_id:
            return
        with self._lock:
            self._cancelled_jobs.add(job_id)
            st = self._states.get(job_id)
            if st is not None and st.get("active"):
                st["phase"] = "CANCELLED"
                st["message"] = "Cancellation requested..."
                st["active"] = False

    def is_cancelled(self, job_id: Optional[str] = None) -> bool:
        """Return True if global shutdown or per-job cancellation was requested."""
        if self._shutdown_event.is_set():
            return True
        if job_id:
            with self._lock:
                return job_id in self._cancelled_jobs
        return False

    @property
    def state(self) -> Dict[str, Any]:
        """Backward-compatible access to the latest job's state dict."""
        with self._lock:
            return self._states.get(self._latest_job_id, self._states[DEFAULT_JOB_ID])

    def _get_or_create_state(self, job_id: Optional[str]) -> tuple[str, Dict[str, Any]]:
        key = job_id or DEFAULT_JOB_ID
        if key not in self._states:
            self._states[key] = _make_initial_state(key)
            self._evict_completed_if_needed()
        return key, self._states[key]

    def _evict_completed_if_needed(self) -> None:
        while len(self._states) > MAX_TRACKED_JOBS:
            evict_key = next(
                (
                    k
                    for k, st in self._states.items()
                    if k != DEFAULT_JOB_ID and k != self._latest_job_id and not st.get("active")
                ),
                None,
            )
            if evict_key is None:
                break
            self._states.pop(evict_key, None)

    def start(self, url: str, job_id: Optional[str] = None) -> None:
        with self._lock:
            self._cancelled_jobs.discard(job_id or DEFAULT_JOB_ID)
            key, st = self._get_or_create_state(job_id)
            self._latest_job_id = key
            st["job_id"] = key
            st["active"] = True
            st["phase"] = "STARTING"
            st["message"] = f"Initializing extraction for {url}..."
            st["pages_scraped"] = 0
            st["records_found"] = 0
            st["details_done"] = 0
            st["details_total"] = 0
            st["percent"] = 5
            st["start_time"] = time.time()
            st["elapsed_seconds"] = 0
            st["recent_logs"] = [f"Connecting to target: {url}"]

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [START] Initializing scraper for: {url}", flush=True)

    def try_reserve(self, url: str, job_id: str) -> bool:
        """
        Atomically check and reserve `job_id` so two concurrent requests cannot
        start with the same custom job_id (eliminating check-then-act TOCTOU races).
        Returns True if reserved, False if already reserved/active/completed.
        """
        if not job_id:
            return False
        with self._lock:
            existing = self._states.get(job_id)
            if existing is not None and (
                existing.get("active") or existing.get("phase") not in {"IDLE", None}
            ):
                return False
            key, st = self._get_or_create_state(job_id)
            self._latest_job_id = key
            st["job_id"] = key
            st["active"] = True
            st["phase"] = "STARTING"
            st["message"] = f"Initializing extraction for {url}..."
            st["pages_scraped"] = 0
            st["records_found"] = 0
            st["details_done"] = 0
            st["details_total"] = 0
            st["percent"] = 5
            st["start_time"] = time.time()
            st["elapsed_seconds"] = 0
            st["recent_logs"] = [f"Connecting to target: {url}"]

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [START] Initializing scraper for: {url}", flush=True)
        return True

    def release_reservation(self, job_id: Optional[str]) -> None:
        """Release an unused or failed setup reservation safely."""
        if not job_id:
            return
        with self._lock:
            st = self._states.get(job_id)
            if st is not None and st.get("phase") == "STARTING":
                self._states.pop(job_id, None)

    def update(
        self,
        phase: str,
        message: str,
        percent: Optional[int] = None,
        pages_scraped: Optional[int] = None,
        records_found: Optional[int] = None,
        details_done: Optional[int] = None,
        details_total: Optional[int] = None,
        log_entry: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._cancelled_jobs.discard(job_id or DEFAULT_JOB_ID)
            key, st = self._get_or_create_state(job_id)
            st["phase"] = phase
            st["message"] = message
            if phase in {"ERROR", "FAILED", "BLOCKED", "REVIEW_REQUIRED", "COMPLETE", "CANCELLED"}:
                st["active"] = False
            if percent is not None:
                st["percent"] = max(0, min(100, percent))
            if pages_scraped is not None:
                st["pages_scraped"] = pages_scraped
            if records_found is not None:
                st["records_found"] = records_found
            if details_done is not None:
                st["details_done"] = details_done
            if details_total is not None:
                st["details_total"] = details_total
            if st["start_time"]:
                st["elapsed_seconds"] = int(time.time() - st["start_time"])

            entry = log_entry or message
            if entry and (not st["recent_logs"] or st["recent_logs"][-1] != entry):
                st["recent_logs"].append(entry)
                if len(st["recent_logs"]) > 10:
                    st["recent_logs"].pop(0)

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [{phase}] {message}", flush=True)

    def complete(self, total_records: int, job_id: Optional[str] = None) -> None:
        with self._lock:
            self._cancelled_jobs.discard(job_id or DEFAULT_JOB_ID)
            key, st = self._get_or_create_state(job_id)
            st["active"] = False
            st["phase"] = "COMPLETE"
            st["message"] = f"Extraction complete! {total_records} exhibitors extracted."
            st["records_found"] = total_records
            st["percent"] = 100
            if st["start_time"]:
                st["elapsed_seconds"] = int(time.time() - st["start_time"])
            st["recent_logs"].append(f"Complete: {total_records} exhibitors ready for export.")

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [COMPLETE] Scrape finished: {total_records} records extracted.", flush=True)

    def get_status(self, job_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            key = job_id or self._latest_job_id
            st = self._states.get(key)
            if st is None:
                return _make_initial_state(key)
            res = dict(st)
            if res["active"] and res["start_time"]:
                res["elapsed_seconds"] = int(time.time() - res["start_time"])
            res["recent_logs"] = list(res["recent_logs"])
            return res


# Global singleton instance managing isolated per-job states
progress_tracker = ProgressTracker()
