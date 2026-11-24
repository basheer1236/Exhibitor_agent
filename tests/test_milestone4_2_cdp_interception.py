"""
Offline Unit and Local Integration Tests for Milestone 4.2:
CDP Fetch Interception, Pre-Dispatch Request Accounting,
and Streaming Static Asset Reconstruction.
"""

import base64
import gzip
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import sync_playwright

from app.browser.asset_manager import M4AssetAccountingManager, AssetState
from app.browser.cdp_interceptor import CDPFetchInterceptor
from app.browser.proxy import EgressProxyServer
from app.browser.security import get_chromium_security_args, get_playwright_proxy_config
from app.core.budget import DataRequestBudget, DualTrackBudget, StaticAssetBudget
from app.discovery.security_gateway import SecurityGateway


# ---------------------------------------------------------------------------
# Test Helpers & Local Test Server Fixture
# ---------------------------------------------------------------------------

class Tuple_Server:
    def __init__(self, port, sock, run_flag):
        self.port = port
        self.sock = sock
        self.run_flag = run_flag

    def stop(self):
        self.run_flag[0] = False
        try:
            self.sock.close()
        except Exception:
            pass


def _start_local_http_server(responses: dict) -> Tuple_Server:
    """
    Spins up an ephemeral local HTTP test server that responds according to a dict:
    { "/path": (status_code, headers_dict, body_bytes) }
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(10)
    port = server.getsockname()[1]
    running = [True]

    def _serve():
        while running[0]:
            try:
                server.settimeout(0.5)
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except Exception:
                break

            try:
                raw_req = conn.recv(4096).decode("iso-8859-1", errors="replace")
                if not raw_req:
                    conn.close()
                    continue

                req_line = raw_req.splitlines()[0]
                path = req_line.split(" ")[1] if len(req_line.split(" ")) > 1 else "/"

                # Match exact route first, then longest prefix
                matched = responses.get(path)
                if matched is None:
                    for route_path in sorted(responses.keys(), key=len, reverse=True):
                        if path.startswith(route_path):
                            matched = responses[route_path]
                            break

                if matched is None:
                    matched = (404, {"Content-Type": "text/plain"}, b"Not Found")

                code, hdrs, body = matched
                status_text = {200: "OK", 301: "Moved Permanently", 302: "Found", 404: "Not Found"}.get(code, "OK")

                hdr_lines = [f"HTTP/1.1 {code} {status_text}"]
                if "Content-Length" not in hdrs and "content-length" not in hdrs:
                    hdrs["Content-Length"] = str(len(body))
                for k, v in hdrs.items():
                    hdr_lines.append(f"{k}: {v}")
                hdr_lines.append("Connection: close")

                resp_bytes = "\r\n".join(hdr_lines).encode("iso-8859-1") + b"\r\n\r\n" + body
                conn.sendall(resp_bytes)
                conn.close()
            except Exception:
                pass

    t = threading.Thread(target=_serve, daemon=True)
    t.start()

    return Tuple_Server(port, server, running)


# ===========================================================================
# Unit Tests: M4AssetAccountingManager
# ===========================================================================

def test_11_javascript_redirect_chain_counts_as_one_asset():
    """Validates that a JS redirect chain (e.g. hop 1 -> hop 2) is tracked under 1 logical asset."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=100_000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    # Hop 1
    assert manager.reserve_asset("asset_bundle", "req_1", "http://example.com/bundle.js", "Script") is True
    assert budget.current_asset_count == 0  # Reserved, not yet committed

    # Hop 2 (Redirect target request)
    assert manager.reserve_asset("asset_bundle", "req_2", "http://cdn.example.com/bundle.js", "Script") is True
    assert budget.current_asset_count == 0  # Reused reservation

    # Finalize
    assert manager.admit_chunk("asset_bundle", 5000) is True
    assert manager.finalize_asset("asset_bundle", success=True) is True

    # Exactly 1 asset count charged to DualTrackBudget
    assert budget.current_asset_count == 1
    assert budget.current_asset_bytes == 5000


def test_12_css_redirect_chain_counts_as_one_asset():
    """Validates that a CSS redirect chain counts as 1 asset."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=5, max_asset_bytes=50_000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    assert manager.reserve_asset("css_style", "req_css_1", "http://example.com/app.css", "Stylesheet") is True
    assert manager.reserve_asset("css_style", "req_css_2", "http://cdn.example.com/app.css", "Stylesheet") is True

    assert manager.admit_chunk("css_style", 2500) is True
    assert manager.finalize_asset("css_style", success=True) is True

    assert budget.current_asset_count == 1
    assert budget.current_asset_bytes == 2500


def test_13_one_asset_delivered_in_50_chunks_counts_as_one_asset():
    """A JavaScript file arriving in 50 chunks must count as one asset, not 50."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=5, max_asset_bytes=100_000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    assert manager.reserve_asset("big_js", "req_big", "http://example.com/big.js", "Script") is True

    # Deliver 50 chunks of 100 bytes each (total 5000 bytes)
    for _ in range(50):
        admitted = manager.admit_chunk("big_js", 100)
        assert admitted is True

    assert manager.finalize_asset("big_js", success=True) is True

    # Assert 1 asset count and 5000 bytes
    assert budget.current_asset_count == 1
    assert budget.current_asset_bytes == 5000


def test_14_concurrent_asset_reservations():
    """Validates that concurrent in-flight asset reservations respect max_asset_count ceiling."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=3, max_asset_bytes=100_000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    assert manager.reserve_asset("a1", "r1", "http://a.com/1.js", "Script") is True
    assert manager.reserve_asset("a2", "r2", "http://a.com/2.js", "Script") is True
    assert manager.reserve_asset("a3", "r3", "http://a.com/3.js", "Script") is True

    # 4th concurrent asset reservation must fail
    assert manager.reserve_asset("a4", "r4", "http://a.com/4.js", "Script") is False

    # Finalize a1 to free capacity
    assert manager.finalize_asset("a1", success=True) is True
    # Now budget has current_asset_count=1, reserved_count=2, total=3 -> still full
    assert manager.reserve_asset("a4", "r4", "http://a.com/4.js", "Script") is False

    # Release a2 without committing (e.g. error)
    manager.release_reservation("a2")
    # Now current=1, reserved=1, total=2 < 3 -> a4 can now be reserved!
    assert manager.reserve_asset("a4", "r4", "http://a.com/4.js", "Script") is True


def test_15_asset_byte_quota_exhaustion():
    """Validates progressive byte limits across concurrent streams."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=1000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    assert manager.reserve_asset("stream1", "r1", "http://a.com/1.js", "Script") is True
    assert manager.reserve_asset("stream2", "r2", "http://a.com/2.js", "Script") is True

    assert manager.admit_chunk("stream1", 400) is True
    assert manager.admit_chunk("stream2", 500) is True

    # Next chunk of 200 bytes would make total 400 + 500 + 200 = 1100 > 1000 -> must reject
    assert manager.admit_chunk("stream1", 200) is False


def test_21_partial_asset_byte_accounting_after_cancellation():
    """Validates that aborted/cancelled assets commit admitted partial bytes."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=10_000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    assert manager.reserve_asset("aborted_asset", "r1", "http://a.com/aborted.js", "Script") is True
    assert manager.admit_chunk("aborted_asset", 350) is True

    # Finalize with success=False (aborted)
    assert manager.finalize_asset("aborted_asset", success=False) is True

    # Partial bytes and 1 asset count recorded
    assert budget.current_asset_count == 1
    assert budget.current_asset_bytes == 350


def test_22_duplicate_finalization_is_rejected():
    """Manager must reject duplicate finalization calls."""
    budget = DualTrackBudget(
        asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=10_000)
    )
    manager = M4AssetAccountingManager(budget=budget)

    assert manager.reserve_asset("dup_asset", "r1", "http://a.com/dup.js", "Script") is True
    assert manager.finalize_asset("dup_asset", success=True) is True

    # Second finalization attempt must return False
    assert manager.finalize_asset("dup_asset", success=True) is False


# ===========================================================================
# Unit Tests: CDPFetchInterceptor Logic & Mocked Protocol Checks
# ===========================================================================

def test_1_cdp_session_initialization():
    """Verifies CDPFetchInterceptor attaches session and enables Fetch domain with correct patterns."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget)

    mock_cdp = MagicMock()
    mock_context = MagicMock()
    mock_context.new_cdp_session.return_value = mock_cdp
    mock_page = MagicMock()
    mock_page.context = mock_context

    interceptor.attach(mock_page)

    mock_context.new_cdp_session.assert_called_once_with(mock_page)
    mock_cdp.on.assert_any_call("Fetch.requestPaused", interceptor._on_request_paused)
    mock_cdp.on.assert_any_call("Fetch.authRequired", interceptor._on_auth_required)
    mock_cdp.send.assert_called_once()
    cmd, payload = mock_cdp.send.call_args[0]
    assert cmd == "Fetch.enable"
    patterns = payload["patterns"]
    assert len(patterns) == 3
    assert {"urlPattern": "*", "requestStage": "Request"} in patterns


def test_2_request_stage_interception():
    """Verifies request stage event triggers pre-dispatch handling."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    event = {
        "requestId": "req_doc_1",
        "request": {"url": "http://127.0.0.1:8080/index.html", "method": "GET"},
        "resourceType": "Document",
    }
    interceptor._on_request_paused(event)

    # Verifies continueRequest sent and Data Track charged
    interceptor._cdp_session.send.assert_called_with("Fetch.continueRequest", {"requestId": "req_doc_1"})
    assert budget.current_data_requests == 1


def test_3_response_stage_script_interception():
    """Verifies response stage Script event takes body stream."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    interceptor._cdp_session.send.side_effect = [
        {"stream": "io_stream_1"},                           # Fetch.takeResponseBodyAsStream
        {"data": "dmFyIGEgPSAxOw==", "base64Encoded": True, "eof": True},  # IO.read
        {},                                                   # IO.close
        {},                                                   # Fetch.fulfillRequest
    ]

    event = {
        "requestId": "req_js_1",
        "request": {"url": "http://example.com/app.js", "method": "GET"},
        "resourceType": "Script",
        "responseStatusCode": 200,
        "responseHeaders": [{"name": "Content-Type", "value": "text/javascript"}],
    }
    # Pre-reserve asset
    interceptor.asset_manager.reserve_asset("asset_req_js_1", "req_js_1", "http://example.com/app.js", "Script")

    interceptor._on_request_paused(event)

    calls = [c[0][0] for c in interceptor._cdp_session.send.call_args_list]
    assert "Fetch.takeResponseBodyAsStream" in calls
    assert "IO.read" in calls
    assert "IO.close" in calls
    assert "Fetch.fulfillRequest" in calls


def test_4_response_stage_stylesheet_interception():
    """Verifies response stage Stylesheet event takes stream and reconstructs response."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    interceptor._cdp_session.send.side_effect = [
        {"stream": "io_stream_css"},
        {"data": "body { color: red; }", "base64Encoded": False, "eof": True},
        {},
        {},
    ]

    event = {
        "requestId": "req_css_1",
        "request": {"url": "http://example.com/style.css", "method": "GET"},
        "resourceType": "Stylesheet",
        "responseStatusCode": 200,
        "responseHeaders": [{"name": "Content-Type", "value": "text/css"}],
    }
    interceptor.asset_manager.reserve_asset("asset_req_css_1", "req_css_1", "http://example.com/style.css", "Stylesheet")

    interceptor._on_request_paused(event)

    calls = [c[0][0] for c in interceptor._cdp_session.send.call_args_list]
    assert "Fetch.fulfillRequest" in calls


def test_5_main_document_data_track_billing():
    """Navigating to a main document consumes 1 Data Track unit."""
    budget = DualTrackBudget(data_track=DataRequestBudget(max_data_requests=10))
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    event = {
        "requestId": "doc_1",
        "request": {"url": "http://127.0.0.1:8000/home", "method": "GET"},
        "resourceType": "Document",
    }
    interceptor._on_request_paused(event)
    assert budget.current_data_requests == 1


def test_6_xhr_api_data_track_billing():
    """XHR and Fetch requests consume Data Track units."""
    budget = DualTrackBudget(data_track=DataRequestBudget(max_data_requests=10))
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    event_xhr = {
        "requestId": "xhr_1",
        "request": {"url": "http://127.0.0.1:8000/api/exhibitors", "method": "GET"},
        "resourceType": "XHR",
    }
    event_fetch = {
        "requestId": "fetch_1",
        "request": {"url": "http://127.0.0.1:8000/api/details", "method": "POST"},
        "resourceType": "Fetch",
    }

    interceptor._on_request_paused(event_xhr)
    interceptor._on_request_paused(event_fetch)
    assert budget.current_data_requests == 2


def test_7_concurrent_request_budget_exhaustion():
    """When Data Track quota is exhausted, subsequent requests are aborted before dispatch."""
    budget = DualTrackBudget(data_track=DataRequestBudget(max_data_requests=2))
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    # Request 1 & 2 succeed
    interceptor._on_request_paused({
        "requestId": "r1",
        "request": {"url": "http://127.0.0.1:8000/1", "method": "GET"},
        "resourceType": "Document",
    })
    interceptor._on_request_paused({
        "requestId": "r2",
        "request": {"url": "http://127.0.0.1:8000/2", "method": "GET"},
        "resourceType": "XHR",
    })
    assert budget.current_data_requests == 2

    # Request 3 must fail with AddressUnreachable and not increment budget further
    interceptor._on_request_paused({
        "requestId": "r3",
        "request": {"url": "http://127.0.0.1:8000/3", "method": "GET"},
        "resourceType": "Fetch",
    })
    assert budget.current_data_requests == 2
    interceptor._cdp_session.send.assert_called_with(
        "Fetch.failRequest", {"requestId": "r3", "errorReason": "AddressUnreachable"}
    )


def test_8_redirect_hops_accounted_exactly_once():
    """Each physical redirect hop consumes 1 Data Track unit."""
    budget = DualTrackBudget(data_track=DataRequestBudget(max_data_requests=10))
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    # 1. Initial request
    interceptor._on_request_paused({
        "requestId": "req_hop_1",
        "request": {"url": "http://127.0.0.1:8000/start", "method": "GET"},
        "resourceType": "Document",
    })
    assert budget.current_data_requests == 1

    # 2. Redirect response
    interceptor._on_request_paused({
        "requestId": "req_hop_1",
        "request": {"url": "http://127.0.0.1:8000/start", "method": "GET"},
        "responseStatusCode": 302,
        "responseHeaders": [{"name": "Location", "value": "/dest"}],
    })

    # 3. Chromium issues new request to /dest
    interceptor._on_request_paused({
        "requestId": "req_hop_2",
        "request": {"url": "http://127.0.0.1:8000/dest", "method": "GET"},
        "resourceType": "Document",
    })
    assert budget.current_data_requests == 2


def test_9_redirect_destination_validation():
    """Redirect to SSRF destination (private IP / cloud metadata) is rejected."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=False)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    # Mock SecurityGateway to report SSRF target
    with patch.object(SecurityGateway, "validate_browser_subresource", return_value=(False, "BLOCKED_SSRF")):
        event = {
            "requestId": "req_redir_bad",
            "request": {"url": "http://example.com/entry", "method": "GET"},
            "responseStatusCode": 302,
            "responseHeaders": [{"name": "Location", "value": "http://169.254.169.254/latest"}],
        }
        interceptor._on_request_paused(event)

        interceptor._cdp_session.send.assert_called_with(
            "Fetch.failRequest", {"requestId": "req_redir_bad", "errorReason": "AccessDenied"}
        )


def test_10_maximum_redirect_hop_enforcement():
    """Redirect chains exceeding max_redirect_hops are aborted."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget, max_redirect_hops=2, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    # Hop 1
    interceptor._on_request_paused({
        "requestId": "r1", "request": {"url": "http://127.0.0.1/1"}, "responseStatusCode": 302,
        "responseHeaders": [{"name": "Location", "value": "http://127.0.0.1/2"}]
    })
    # Hop 2
    interceptor._on_request_paused({
        "requestId": "r2", "request": {"url": "http://127.0.0.1/2"}, "responseStatusCode": 302,
        "responseHeaders": [{"name": "Location", "value": "http://127.0.0.1/3"}]
    })
    # Hop 3 (Exceeds max_redirect_hops=2)
    interceptor._on_request_paused({
        "requestId": "r3", "request": {"url": "http://127.0.0.1/3"}, "responseStatusCode": 302,
        "responseHeaders": [{"name": "Location", "value": "http://127.0.0.1/4"}]
    })

    interceptor._cdp_session.send.assert_called_with(
        "Fetch.failRequest", {"requestId": "r3", "errorReason": "AccessDenied"}
    )


def test_16_accepted_response_reconstruction():
    """Accepted response sends Fetch.fulfillRequest with base64 body."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    interceptor._cdp_session.send.side_effect = [
        {"stream": "stream_1"},
        {"data": "console.log('hi');", "base64Encoded": False, "eof": True},
        {},
        {},
    ]
    interceptor.asset_manager.reserve_asset("asset_recon", "req_recon", "http://example.com/app.js", "Script")

    interceptor._on_request_paused({
        "requestId": "req_recon",
        "request": {"url": "http://example.com/app.js"},
        "resourceType": "Script",
        "responseStatusCode": 200,
        "responseHeaders": [{"name": "Content-Type", "value": "text/javascript"}],
    })

    # Verify fulfillRequest call payload
    fulfill_call = [c for c in interceptor._cdp_session.send.call_args_list if c[0][0] == "Fetch.fulfillRequest"][0]
    payload = fulfill_call[0][1]
    assert payload["requestId"] == "req_recon"
    assert payload["responseCode"] == 200
    assert payload["body"] == base64.b64encode(b"console.log('hi');").decode("ascii")


def test_22_io_close_failure_cleanup():
    """Failure in IO.close must not prevent request resolution or asset finalization."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    def _mock_send(cmd, payload):
        if cmd == "Fetch.takeResponseBodyAsStream":
            return {"stream": "stream_broken_close"}
        if cmd == "IO.read":
            return {"data": "let x = 1;", "base64Encoded": False, "eof": True}
        if cmd == "IO.close":
            raise RuntimeError("IO channel closed prematurely")
        if cmd == "Fetch.fulfillRequest":
            return {}
        return {}

    interceptor._cdp_session.send.side_effect = _mock_send
    interceptor.asset_manager.reserve_asset("asset_io_err", "req_io_err", "http://example.com/test.js", "Script")

    interceptor._on_request_paused({
        "requestId": "req_io_err",
        "request": {"url": "http://example.com/test.js"},
        "resourceType": "Script",
        "responseStatusCode": 200,
        "responseHeaders": [],
    })

    # Asset should still finalize successfully despite IO.close error
    state = interceptor.asset_manager.get_asset_state("asset_io_err")
    assert state is not None
    assert state.is_finalized is True
    assert state.is_aborted is False


def test_23_duplicate_event_handling_prevention():
    """Duplicate requestPaused events for the same requestId must be safely ignored."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)
    interceptor._cdp_session = MagicMock()
    interceptor._is_attached = True

    event = {
        "requestId": "dup_event_1",
        "request": {"url": "http://127.0.0.1/data", "method": "GET"},
        "resourceType": "Document",
    }
    interceptor._on_request_paused(event)
    interceptor._on_request_paused(event)

    # Exactly 1 continueRequest sent and 1 Data Track unit charged
    assert budget.current_data_requests == 1
    assert interceptor._cdp_session.send.call_count == 1


def test_25_cdp_session_detachment_and_cleanup():
    """Detaching CDP session disables Fetch domain, closes handles, and detaches cleanly."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget)
    mock_cdp = MagicMock()
    interceptor._cdp_session = mock_cdp
    interceptor._is_attached = True
    interceptor._open_io_handles.add("linger_handle_1")

    interceptor.detach()

    mock_cdp.send.assert_any_call("IO.close", {"handle": "linger_handle_1"})
    mock_cdp.send.assert_any_call("Fetch.disable", {})
    mock_cdp.detach.assert_called_once()
    assert interceptor._is_attached is False


# ===========================================================================
# Local Chromium Integration Tests (Offline Localhost Fixtures)
# ===========================================================================

def test_17_javascript_executes_correctly_after_fulfillment():
    """
    Chromium integration: loads HTML requesting a script, CDP intercepts,
    streams, fulfills response, and verifies JavaScript executes in page context.
    """
    server = _start_local_http_server({
        "/": (200, {"Content-Type": "text/html"}, b"<html><head><script src='/app.js'></script></head><body><h1>OK</h1></body></html>"),
        "/app.js": (200, {"Content-Type": "text/javascript"}, b"window.__test_executed = 42;"),
    })
    try:
        budget = DualTrackBudget(
            asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=100_000)
        )
        interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            interceptor.attach(page)

            page.goto(f"http://127.0.0.1:{server.port}/", wait_until="domcontentloaded")
            val = page.evaluate("window.__test_executed")
            assert val == 42

            interceptor.detach()
            browser.close()

        assert budget.current_asset_count == 1
        assert budget.current_asset_bytes == len(b"window.__test_executed = 42;")
    finally:
        server.stop()


def test_18_compressed_javascript_reconstruction():
    """Chromium integration: serves gzip-compressed JS, CDP reconstructs, verifies JS runs."""
    raw_js = b"window.__gzip_ok = 'decompressed_successfully';"
    gz_js = gzip.compress(raw_js)

    server = _start_local_http_server({
        "/": (200, {"Content-Type": "text/html"}, b"<html><head><script src='/gz.js'></script></head><body>GZ</body></html>"),
        "/gz.js": (200, {"Content-Type": "text/javascript", "Content-Encoding": "gzip"}, gz_js),
    })
    try:
        budget = DualTrackBudget()
        interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            interceptor.attach(page)

            page.goto(f"http://127.0.0.1:{server.port}/", wait_until="domcontentloaded")
            val = page.evaluate("window.__gzip_ok")
            assert val == "decompressed_successfully"

            interceptor.detach()
            browser.close()
    finally:
        server.stop()


def test_19_compressed_css_reconstruction():
    """Chromium integration: serves gzip-compressed CSS, CDP reconstructs, styles apply."""
    raw_css = b"body { background-color: rgb(255, 0, 0); }"
    gz_css = gzip.compress(raw_css)

    server = _start_local_http_server({
        "/": (200, {"Content-Type": "text/html"}, b"<html><head><link rel='stylesheet' href='/style.css'></head><body>Styled</body></html>"),
        "/style.css": (200, {"Content-Type": "text/css", "Content-Encoding": "gzip"}, gz_css),
    })
    try:
        budget = DualTrackBudget()
        interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            interceptor.attach(page)

            page.goto(f"http://127.0.0.1:{server.port}/")
            page.wait_for_function("window.getComputedStyle(document.body).backgroundColor === 'rgb(255, 0, 0)'", timeout=5000)
            bg_color = page.evaluate("window.getComputedStyle(document.body).backgroundColor")
            assert bg_color == "rgb(255, 0, 0)"

            interceptor.detach()
            browser.close()
    finally:
        server.stop()


def test_20_oversized_response_cancellation():
    """
    Chromium integration: asset exceeds byte budget; interceptor triggers Path A
    (closes stream, sends Fetch.failRequest), script does NOT execute.
    """
    big_js = b"window.__oversized_executed = true;" + (b" " * 5000)

    server = _start_local_http_server({
        "/": (200, {"Content-Type": "text/html"}, b"<html><head><script src='/big.js'></script></head><body>Big</body></html>"),
        "/big.js": (200, {"Content-Type": "text/javascript"}, big_js),
    })
    try:
        # Budget only allows 100 bytes for static assets
        budget = DualTrackBudget(
            asset_track=StaticAssetBudget(max_asset_count=10, max_asset_bytes=100)
        )
        interceptor = CDPFetchInterceptor(
            budget=budget,
            chunk_size=64,  # Read in small 64-byte chunks
            allow_localhost_for_tests=True,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            interceptor.attach(page)

            page.goto(f"http://127.0.0.1:{server.port}/", wait_until="domcontentloaded")
            val = page.evaluate("window.__oversized_executed")
            assert val is None  # Script failed to load and execute!

            interceptor.detach()
            browser.close()

        # Partial bytes committed to budget (first 64-byte chunk admitted, 2nd chunk rejected)
        assert budget.current_asset_count == 1
        assert budget.current_asset_bytes == 64
    finally:
        server.stop()


def test_24_browser_page_closure_during_a_paused_request():
    """Closing page while interceptor is attached detaches cleanly without crashing."""
    budget = DualTrackBudget()
    interceptor = CDPFetchInterceptor(budget=budget, allow_localhost_for_tests=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        interceptor.attach(page)

        # Close page directly
        page.close()
        assert interceptor._is_attached is False
        browser.close()


def test_26_existing_m4_1_proxy_integration_remains_functional():
    """
    Validates end-to-end compatibility:
    EgressProxyServer routes outbound traffic, while CDPFetchInterceptor
    inspects and governs requests in the same browser session.
    """
    server = _start_local_http_server({
        "/": (200, {"Content-Type": "text/html"}, b"<html><head><script src='/app.js'></script></head><body>Proxy+CDP</body></html>"),
        "/app.js": (200, {"Content-Type": "text/javascript"}, b"window.__full_integration = 'OK';"),
    })
    try:
        proxy = EgressProxyServer(username="agent42", password="secretkey4242")
        proxy.start()

        with patch.object(SecurityGateway, "validate_http_target", side_effect=lambda u, **kw: (u, ["127.0.0.1"])), \
             patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

            playwright_proxy = get_playwright_proxy_config(proxy)
            chromium_args = get_chromium_security_args(proxy)

            budget = DualTrackBudget()
            interceptor = CDPFetchInterceptor(
                budget=budget,
                proxy_server=proxy,
                allow_localhost_for_tests=True,
            )

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=chromium_args,
                    proxy=playwright_proxy,
                )
                page = browser.new_page()
                interceptor.attach(page)

                page.goto(f"http://127.0.0.1:{server.port}/")
                page.wait_for_function("window.__full_integration === 'OK'", timeout=5000)
                val = page.evaluate("window.__full_integration")
                assert val == "OK"

                interceptor.detach()
                browser.close()

        proxy.shutdown()
    finally:
        server.stop()
