"""
Process-isolated worker pool for CPU-bound HTML DOM parsing.

Enforces:
1. Concurrency limit via BoundedSemaphore (default max 4 workers).
2. Explicit worker message protocol with runtime validation.
3. Bounded queue reads without Queue.empty().
4. Exception-safe process startup and cleanup.
5. Progressive escalation (graceful join -> terminate -> kill).
6. Nonzero exit code verification (rejects crash/segfault even if queue received data).
7. Resource deallocation (queue.close(), queue.join_thread(), proc.close()).
"""

import importlib
import logging
import multiprocessing as mp
import os
import queue as pyqueue
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from app.extraction.adapters.models import ExtractionResult, WorkerMessage
from app.extraction.normalizer import normalize_record
from app.models.exhibitor import ExhibitorRecord

logger = logging.getLogger(__name__)


def _worker_entrypoint(
    html: str,
    source_url: str,
    result_queue: Any,
    target_func_path: Optional[str] = None,
) -> None:
    """
    Top-level entrypoint executed inside the spawned worker process.
    Must remain at module level for Windows multiprocessing pickling.
    """
    pid = os.getpid()
    start_t = time.perf_counter()

    try:
        if target_func_path:
            mod_name, func_name = target_func_path.split(":")
            mod = importlib.import_module(mod_name)
            parse_fn = getattr(mod, func_name)
        else:
            from app.extraction.adapters.scrapling_adapter import _parse_scrapling_internal
            parse_fn = _parse_scrapling_internal

        records = parse_fn(html=html, source_url=source_url)

        duration_ms = (time.perf_counter() - start_t) * 1000.0
        msg = WorkerMessage(
            status="SUCCESS",
            records=records if isinstance(records, list) else [],
            worker_pid=pid,
            metrics={"duration_ms": duration_ms, "record_count": len(records) if isinstance(records, list) else 0},
        )
        result_queue.put(msg.model_dump())
    except Exception as exc:
        duration_ms = (time.perf_counter() - start_t) * 1000.0
        msg = WorkerMessage(
            status="ERROR",
            error=str(exc),
            error_type=type(exc).__name__,
            worker_pid=pid,
            metrics={"duration_ms": duration_ms},
        )
        try:
            result_queue.put(msg.model_dump())
        except Exception as q_err:
            logger.error("Failed to enqueue error message in worker PID %s: %s", pid, q_err)


class ParserWorkerPool:
    """
    Manages process-isolated HTML parser worker lifecycles with bounded concurrency,
    strict timeouts, and safe resource cleanup.
    """

    def __init__(
        self,
        max_workers: Optional[int] = None,
        default_timeout: Optional[float] = None,
    ) -> None:
        if max_workers is None:
            max_workers = int(os.getenv("SCRAPER_PARSER_MAX_WORKERS", "4"))
        if default_timeout is None:
            default_timeout = float(os.getenv("SCRAPER_PARSER_TIMEOUT_SECONDS", "15.0"))

        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")

        self._max_workers = max_workers
        self._default_timeout = default_timeout
        self._semaphore = threading.BoundedSemaphore(self._max_workers)
        self._ctx = mp.get_context("spawn")

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def default_timeout(self) -> float:
        return self._default_timeout

    def execute_parse(
        self,
        html: str,
        source_url: str,
        timeout: Optional[float] = None,
        target_func_path: Optional[str] = None,
    ) -> ExtractionResult:
        """
        Execute HTML parsing in a dedicated worker process under strict concurrency,
        timeout, and lifecycle management.
        """
        actual_timeout = timeout if timeout is not None else self._default_timeout
        start_t = time.perf_counter()

        # Acquire concurrency slot with exception safety
        acquired = self._semaphore.acquire(blocking=True, timeout=actual_timeout)
        if not acquired:
            return ExtractionResult(
                status="TIMEOUT",
                error_message=f"Worker pool concurrency limit ({self._max_workers}) exceeded; acquisition timed out",
                metrics={"duration_ms": (time.perf_counter() - start_t) * 1000.0},
            )

        queue = None
        proc = None
        raw_msg = None
        timed_out = False
        queue_error: Optional[str] = None

        try:
            queue = self._ctx.Queue()
            proc = self._ctx.Process(
                target=_worker_entrypoint,
                args=(html, source_url, queue, target_func_path),
            )
            proc.start()

            # Bounded read from queue without Queue.empty(), checking early process termination
            poll_interval = 0.1
            deadline = time.perf_counter() + actual_timeout
            try:
                while time.perf_counter() < deadline:
                    try:
                        raw_msg = queue.get(timeout=poll_interval)
                        break
                    except pyqueue.Empty:
                        if not proc.is_alive():
                            # Process terminated before enqueueing message
                            break
                else:
                    timed_out = True
            except Exception as q_err:
                queue_error = f"Queue read failure: {q_err}"

            # Graceful shutdown attempt followed by progressive escalation
            proc.join(timeout=1.0)
            if proc.is_alive():
                logger.warning("Worker PID %s did not terminate gracefully; escalating to terminate()", proc.pid)
                proc.terminate()
                proc.join(timeout=1.0)
                if proc.is_alive():
                    logger.warning("Worker PID %s did not terminate; escalating to kill()", proc.pid)
                    proc.kill()
                    proc.join(timeout=1.0)

            # Verify actual process termination
            if proc.is_alive():
                logger.error("CRITICAL: Worker PID %s remains alive after kill escalation!", proc.pid)

            exit_code = proc.exitcode

        except Exception as start_err:
            logger.error("Process worker execution exception: %s", start_err)
            return ExtractionResult(
                status="ERROR",
                error_message=f"Process worker execution failed: {start_err}",
                metrics={"duration_ms": (time.perf_counter() - start_t) * 1000.0},
            )
        finally:
            # Safe cleanup of queue and process resources
            if queue is not None:
                try:
                    queue.close()
                    queue.join_thread()
                except Exception as q_clean_err:
                    logger.warning("Queue cleanup error: %s", q_clean_err)

            if proc is not None:
                try:
                    if not proc.is_alive():
                        proc.close()
                    else:
                        proc.kill()
                        proc.join(timeout=0.5)
                        if not proc.is_alive():
                            proc.close()
                except Exception as p_clean_err:
                    logger.warning("Process close error: %s", p_clean_err)

            # Always release concurrency semaphore slot
            self._semaphore.release()

        duration_ms = (time.perf_counter() - start_t) * 1000.0

        # Post-execution status assessment
        if timed_out:
            return ExtractionResult(
                status="TIMEOUT",
                error_message=f"Worker execution timed out after {actual_timeout:.1f}s",
                metrics={"duration_ms": duration_ms, "exit_code": exit_code},
            )

        if exit_code != 0:
            return ExtractionResult(
                status="CRASH",
                error_message=f"Worker process exited abnormally with code {exit_code}",
                metrics={"duration_ms": duration_ms, "exit_code": exit_code},
            )

        if queue_error:
            return ExtractionResult(
                status="ERROR",
                error_message=queue_error,
                metrics={"duration_ms": duration_ms, "exit_code": exit_code},
            )

        if raw_msg is None:
            return ExtractionResult(
                status="ERROR",
                error_message="Worker terminated without sending result message",
                metrics={"duration_ms": duration_ms, "exit_code": exit_code},
            )

        # Validate runtime message structure
        try:
            if isinstance(raw_msg, dict):
                worker_msg = WorkerMessage.model_validate(raw_msg)
            elif isinstance(raw_msg, WorkerMessage):
                worker_msg = raw_msg
            else:
                return ExtractionResult(
                    status="ERROR",
                    error_message=f"Invalid worker message payload type: {type(raw_msg)}",
                    metrics={"duration_ms": duration_ms, "exit_code": exit_code},
                )
        except Exception as val_err:
            return ExtractionResult(
                status="ERROR",
                error_message=f"Malformed worker message payload: {val_err}",
                metrics={"duration_ms": duration_ms, "exit_code": exit_code},
            )

        if worker_msg.status == "ERROR":
            return ExtractionResult(
                status="ERROR",
                error_message=f"Worker exception ({worker_msg.error_type}): {worker_msg.error}",
                metrics={"duration_ms": duration_ms, "worker_metrics": worker_msg.metrics, "exit_code": exit_code},
            )

        # Convert and validate records against existing Agent 1 contracts
        validated_records: List[ExhibitorRecord] = []
        for rec_dict in worker_msg.records:
            try:
                raw_rec = ExhibitorRecord(**rec_dict)
                validated_records.append(normalize_record(raw_rec))
            except Exception as rec_err:
                logger.warning("Worker record validation skipped invalid entry: %s", rec_err)

        return ExtractionResult(
            status="SUCCESS",
            records=validated_records,
            metrics={
                "duration_ms": duration_ms,
                "worker_metrics": worker_msg.metrics,
                "exit_code": exit_code,
                "raw_count": len(worker_msg.records),
                "validated_count": len(validated_records),
            },
        )
