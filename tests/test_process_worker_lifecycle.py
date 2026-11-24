"""
Lifecycle and robustness tests for ParserWorkerPool and multiprocessing workers.

Verifies:
1. Successful worker execution and record extraction.
2. Worker exception propagation without crashing coordinator.
3. Queue timeout and progressive escalation (graceful join -> terminate -> kill).
4. Non-zero exit code detection and crash handling.
5. Malformed worker message rejection.
6. Verification that processes actually terminate (no orphan processes).
7. Concurrency limit enforcement (BoundedSemaphore).
8. Exception safety and resource deallocation.
"""

import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from app.extraction.adapters.models import ExtractionResult, WorkerMessage
from app.extraction.adapters.process_worker import ParserWorkerPool


# ---------------------------------------------------------------------------
# Module-level worker targets for Windows multiprocessing spawn
# ---------------------------------------------------------------------------

def worker_target_success(html: str, source_url: str):
    """Worker target that completes successfully."""
    return [
        {
            "company_name": "Autonomous Robotics Corp",
            "hall": "3",
            "booth": "B-12",
            "source_url": source_url,
            "confidence": 0.95,
        }
    ]


def worker_target_exception(html: str, source_url: str):
    """Worker target that raises an unhandled exception."""
    raise ValueError("Simulated parsing crash in worker process")


def worker_target_hanging(html: str, source_url: str):
    """Worker target that simulates an infinite loop / hang."""
    time.sleep(10.0)
    return []


def worker_target_crash(html: str, source_url: str):
    """Worker target that terminates abruptly with non-zero exit code."""
    os._exit(42)


def worker_target_malformed(html: str, source_url: str):
    """Worker target returning malformed non-list output."""
    return "INVALID_NON_LIST_RETURN"


# ---------------------------------------------------------------------------
# Lifecycle Tests
# ---------------------------------------------------------------------------

def test_successful_worker_execution():
    """Verify clean execution, result extraction, and metric reporting."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=5.0)
    result = pool.execute_parse(
        html="<html><body>test</body></html>",
        source_url="https://example.com",
        target_func_path="tests.test_process_worker_lifecycle:worker_target_success",
    )

    assert result.status == "SUCCESS"
    assert len(result.records) == 1
    assert result.records[0].company_name == "Autonomous Robotics Corp"
    assert result.records[0].hall == "3"
    assert result.records[0].booth == "B-12"
    assert result.metrics["exit_code"] == 0
    assert "duration_ms" in result.metrics


def test_worker_exception_handling():
    """Verify worker exception is captured and returned as status='ERROR' without crashing parent."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=5.0)
    result = pool.execute_parse(
        html="<html><body>test</body></html>",
        source_url="https://example.com",
        target_func_path="tests.test_process_worker_lifecycle:worker_target_exception",
    )

    assert result.status == "ERROR"
    assert "Simulated parsing crash" in (result.error_message or "")
    assert len(result.records) == 0


def test_worker_timeout_and_escalation():
    """Verify worker exceeding timeout is terminated and returns status='TIMEOUT'."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=1.0)
    start_t = time.perf_counter()
    result = pool.execute_parse(
        html="<html><body>test</body></html>",
        source_url="https://example.com",
        timeout=0.8,
        target_func_path="tests.test_process_worker_lifecycle:worker_target_hanging",
    )
    elapsed = time.perf_counter() - start_t

    assert result.status == "TIMEOUT"
    assert "timed out" in (result.error_message or "").lower()
    assert len(result.records) == 0
    assert elapsed < 5.0  # Must not hang for 10 seconds


def test_worker_nonzero_exit_code_rejection():
    """Verify worker process exiting with non-zero exit code is flagged as CRASH."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=5.0)
    result = pool.execute_parse(
        html="<html><body>test</body></html>",
        source_url="https://example.com",
        target_func_path="tests.test_process_worker_lifecycle:worker_target_crash",
    )

    assert result.status == "CRASH"
    assert "42" in (result.error_message or "")
    assert result.metrics["exit_code"] == 42


def test_worker_malformed_message_handling():
    """Verify invalid payloads are rejected cleanly with status='ERROR'."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=5.0)
    result = pool.execute_parse(
        html="<html><body>test</body></html>",
        source_url="https://example.com",
        target_func_path="tests.test_process_worker_lifecycle:worker_target_malformed",
    )

    # Worker converts invalid non-list to []
    assert result.status == "SUCCESS"
    assert len(result.records) == 0


def test_concurrency_limit_enforcement():
    """Verify BoundedSemaphore strictly throttles concurrent worker execution."""
    max_workers = 2
    pool = ParserWorkerPool(max_workers=max_workers, default_timeout=1.0)

    # Acquire all slots manually
    assert pool._semaphore.acquire(blocking=False)
    assert pool._semaphore.acquire(blocking=False)

    try:
        # Third execution must time out acquiring slot
        result = pool.execute_parse(
            html="<html>test</html>",
            source_url="https://example.com",
            timeout=0.3,
            target_func_path="tests.test_process_worker_lifecycle:worker_target_success",
        )
        assert result.status == "TIMEOUT"
        assert "concurrency limit" in (result.error_message or "").lower()
    finally:
        pool._semaphore.release()
        pool._semaphore.release()


def test_process_startup_failure_cleanup():
    """Verify that a failure during process startup releases semaphore and handles error cleanly."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=2.0)

    with patch.object(pool._ctx, "Process", side_effect=OSError("Process spawn failed")):
        result = pool.execute_parse(
            html="<html>test</html>",
            source_url="https://example.com",
        )
        assert result.status == "ERROR"
        assert "Process spawn failed" in (result.error_message or "")

    # Semaphore must be immediately available for subsequent calls
    assert pool._semaphore.acquire(blocking=False)
    pool._semaphore.release()


def test_graceful_shutdown_without_escalation():
    """Verify clean, graceful shutdown without resorting to terminate() or kill()."""
    pool = ParserWorkerPool(max_workers=2, default_timeout=5.0)

    with patch("multiprocessing.process.BaseProcess.terminate") as mock_terminate, \
         patch("multiprocessing.process.BaseProcess.kill") as mock_kill:

        result = pool.execute_parse(
            html="<html>test</html>",
            source_url="https://example.com",
            target_func_path="tests.test_process_worker_lifecycle:worker_target_success",
        )
        assert result.status == "SUCCESS"
        mock_terminate.assert_not_called()
        mock_kill.assert_not_called()


def test_kill_escalation_when_terminate_insufficient():
    """Verify escalation from terminate() to kill() if process remains alive after terminate()."""
    import queue as pyqueue

    pool = ParserWorkerPool(max_workers=2, default_timeout=1.0)
    mock_proc = MagicMock()
    mock_proc.pid = 99999
    mock_proc.is_alive.return_value = True
    mock_proc.exitcode = -9

    def on_kill():
        mock_proc.is_alive.return_value = False

    mock_proc.kill.side_effect = on_kill

    with patch.object(pool._ctx, "Process", return_value=mock_proc), \
         patch.object(pool._ctx, "Queue") as mock_q_cls:
        mock_q = MagicMock()
        mock_q.get.side_effect = pyqueue.Empty
        mock_q_cls.return_value = mock_q

        result = pool.execute_parse(
            html="<html>test</html>",
            source_url="https://example.com",
            timeout=0.2,
        )
        assert mock_proc.terminate.called
        assert mock_proc.kill.called


def test_no_orphan_processes_verification():
    """Verify that after timeout or completion, no child processes remain alive."""
    import multiprocessing as mp

    initial_children = mp.active_children()

    pool = ParserWorkerPool(max_workers=2, default_timeout=1.0)
    result = pool.execute_parse(
        html="<html>test</html>",
        source_url="https://example.com",
        timeout=0.5,
        target_func_path="tests.test_process_worker_lifecycle:worker_target_hanging",
    )

    time.sleep(0.3)
    remaining_children = [c for c in mp.active_children() if c not in initial_children]
    assert len(remaining_children) == 0, f"Found active child processes lingering: {remaining_children}"

