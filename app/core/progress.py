"""
Central thread-safe progress tracking and live status reporting for Universal Exhibitor Agent.
Enables real-time progress updates in the web dashboard and terminal logs.
"""

import threading
import time
from typing import Any, Dict, List, Optional


class ProgressTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state: Dict[str, Any] = {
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

    def start(self, url: str) -> None:
        with self._lock:
            self.state["active"] = True
            self.state["phase"] = "STARTING"
            self.state["message"] = f"Initializing extraction for {url}..."
            self.state["pages_scraped"] = 0
            self.state["records_found"] = 0
            self.state["details_done"] = 0
            self.state["details_total"] = 0
            self.state["percent"] = 5
            self.state["start_time"] = time.time()
            self.state["elapsed_seconds"] = 0
            self.state["recent_logs"] = [f"Connecting to target: {url}"]

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [START] Initializing scraper for: {url}", flush=True)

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
    ) -> None:
        with self._lock:
            self.state["phase"] = phase
            self.state["message"] = message
            if percent is not None:
                self.state["percent"] = max(0, min(100, percent))
            if pages_scraped is not None:
                self.state["pages_scraped"] = pages_scraped
            if records_found is not None:
                self.state["records_found"] = records_found
            if details_done is not None:
                self.state["details_done"] = details_done
            if details_total is not None:
                self.state["details_total"] = details_total
            if self.state["start_time"]:
                self.state["elapsed_seconds"] = int(time.time() - self.state["start_time"])

            entry = log_entry or message
            if entry and (not self.state["recent_logs"] or self.state["recent_logs"][-1] != entry):
                self.state["recent_logs"].append(entry)
                if len(self.state["recent_logs"]) > 10:
                    self.state["recent_logs"].pop(0)

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [{phase}] {message}", flush=True)

    def complete(self, total_records: int) -> None:
        with self._lock:
            self.state["active"] = False
            self.state["phase"] = "COMPLETE"
            self.state["message"] = f"Extraction complete! {total_records} exhibitors extracted."
            self.state["percent"] = 100
            if self.state["start_time"]:
                self.state["elapsed_seconds"] = int(time.time() - self.state["start_time"])
            self.state["recent_logs"].append(f"Complete: {total_records} exhibitors ready for export.")

        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] [COMPLETE] Scrape finished: {total_records} records extracted.", flush=True)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            res = dict(self.state)
            if res["active"] and res["start_time"]:
                res["elapsed_seconds"] = int(time.time() - res["start_time"])
            res["recent_logs"] = list(res["recent_logs"])
            return res


# Global singleton instance
progress_tracker = ProgressTracker()
