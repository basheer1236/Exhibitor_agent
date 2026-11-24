"""
Unit and integration test suite for Milestone 4.1:
Browser Egress Proxy and Security Configuration.
Tests execute strictly offline using controlled mock transports and local loopback fixtures.
"""

import base64
import socket
import threading
import time
from unittest.mock import patch, MagicMock, ANY

import pytest

from app.browser.proxy import EgressProxyServer
from app.browser.security import (
    get_chromium_security_args,
    get_playwright_proxy_config,
    configure_browser_context,
    setup_websocket_restrictions,
)
from app.discovery.security_gateway import SecurityGateway
from app.guardrails.url import SSRFError, SecurityError


# ---------------------------------------------------------------------------
# Helper utilities for raw socket interaction with EgressProxyServer
# ---------------------------------------------------------------------------

def _send_raw_proxy_request(
    proxy: EgressProxyServer,
    request_bytes: bytes,
    timeout: float = 3.0,
) -> bytes:
    """Sends raw bytes to proxy and reads response bytes until closed or timeout."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect((proxy.host, proxy.port))
    try:
        s.sendall(request_bytes)
        response = bytearray()
        while True:
            try:
                chunk = s.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)
                if b"\r\n\r\n" in response and (
                    b"HTTP/1.1 4" in response
                    or b"HTTP/1.1 5" in response
                    or b"HTTP/1.1 200 Connection Established" in response
                    or b"HTTP/1.1 302" in response
                    or b"HTTP/1.1 200 OK" in response
                ):
                    break
            except socket.timeout:
                break
        return bytes(response)
    finally:
        try:
            s.close()
        except Exception:
            pass


def _make_auth_header(user: str, pwd: str) -> str:
    creds = f"{user}:{pwd}"
    encoded = base64.b64encode(creds.encode("utf-8")).decode("ascii")
    return f"Proxy-Authorization: Basic {encoded}\r\n"


# ---------------------------------------------------------------------------
# Test Cases 1-20: Offline Unit Tests
# ---------------------------------------------------------------------------

def test_1_proxy_starts_on_ephemeral_port():
    proxy = EgressProxyServer()
    try:
        proxy.start()
        assert proxy.port > 0
        assert proxy.host == "127.0.0.1"
        assert proxy.proxy_url == f"http://127.0.0.1:{proxy.port}"
    finally:
        proxy.shutdown()


def test_2_proxy_shuts_down_cleanly():
    proxy = EgressProxyServer()
    proxy.start()
    port = proxy.port
    proxy.shutdown()

    # Attempting to connect to the bound port should now fail
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    with pytest.raises((socket.error, ConnectionRefusedError, OSError)):
        s.connect(("127.0.0.1", port))
    s.close()


def test_3_valid_basic_authentication_succeeds():
    # Start local mock target server on an ephemeral port
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(1)
    target_port = target_server.getsockname()[1]

    def target_handler():
        try:
            conn, _ = target_server.accept()
            conn.recv(1024)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
            conn.close()
        except Exception:
            pass
        finally:
            target_server.close()

    threading.Thread(target=target_handler, daemon=True).start()

    proxy = EgressProxyServer(username="testuser", password="secretpassword")
    proxy.start()
    try:
        with patch.object(SecurityGateway, "validate_http_target", return_value=(f"http://127.0.0.1:{target_port}/", ["127.0.0.1"])), \
             patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

            auth_hdr = _make_auth_header("testuser", "secretpassword")
            req = f"GET http://127.0.0.1:{target_port}/ HTTP/1.1\r\nHost: 127.0.0.1:{target_port}\r\n{auth_hdr}\r\n".encode("ascii")

            resp = _send_raw_proxy_request(proxy, req)
            assert b"407 Proxy Authentication Required" not in resp
            assert b"HTTP/1.1 200 OK" in resp
    finally:
        proxy.shutdown()


def test_4_invalid_authentication_receives_407():
    proxy = EgressProxyServer(username="testuser", password="secretpassword")
    proxy.start()
    try:
        # Case A: Missing authentication header
        req_no_auth = b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n"
        resp_no_auth = _send_raw_proxy_request(proxy, req_no_auth)
        assert b"407 Proxy Authentication Required" in resp_no_auth
        assert b'Proxy-Authenticate: Basic realm="UniversalExhibitorEgress"' in resp_no_auth

        # Case B: Wrong password
        auth_hdr_wrong = _make_auth_header("testuser", "wrongpassword")
        req_wrong = f"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n{auth_hdr_wrong}\r\n".encode("ascii")
        resp_wrong = _send_raw_proxy_request(proxy, req_wrong)
        assert b"407 Proxy Authentication Required" in resp_wrong
    finally:
        proxy.shutdown()


def test_5_proxy_credentials_are_not_forwarded():
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(1)
    target_port = target_server.getsockname()[1]

    received_headers = bytearray()

    def target_handler():
        try:
            conn, _ = target_server.accept()
            chunk = conn.recv(4096)
            received_headers.extend(chunk)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            conn.close()
        except Exception:
            pass
        finally:
            target_server.close()

    threading.Thread(target=target_handler, daemon=True).start()

    proxy = EgressProxyServer(username="agent", password="secretpassword123")
    proxy.start()
    try:
        with patch.object(SecurityGateway, "validate_http_target", return_value=(f"http://127.0.0.1:{target_port}/", ["127.0.0.1"])), \
             patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

            auth_hdr = _make_auth_header("agent", "secretpassword123")
            req = f"GET http://127.0.0.1:{target_port}/ HTTP/1.1\r\nHost: 127.0.0.1:{target_port}\r\n{auth_hdr}\r\n".encode("ascii")

            _send_raw_proxy_request(proxy, req)

            # Assert Proxy-Authorization was stripped before forwarding to target
            assert b"Proxy-Authorization" not in received_headers
            assert b"secretpassword123" not in received_headers
    finally:
        proxy.shutdown()


def test_6_loopback_destinations_are_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        auth = _make_auth_header("agent", "pass")
        req = f"GET http://127.0.0.1:8080/admin HTTP/1.1\r\nHost: 127.0.0.1:8080\r\n{auth}\r\n".encode("ascii")
        resp = _send_raw_proxy_request(proxy, req)

        assert b"403 Forbidden" in resp
        assert b"SSRF Target Blocked" in resp
    finally:
        proxy.shutdown()


def test_7_private_ipv4_destinations_are_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        auth = _make_auth_header("agent", "pass")
        for private_host in ["10.0.0.1", "192.168.1.1", "172.16.0.1"]:
            req = f"GET http://{private_host}/ HTTP/1.1\r\nHost: {private_host}\r\n{auth}\r\n".encode("ascii")
            resp = _send_raw_proxy_request(proxy, req)
            assert b"403 Forbidden" in resp
    finally:
        proxy.shutdown()


def test_8_private_ipv6_destinations_are_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        auth = _make_auth_header("agent", "pass")
        for ipv6_host in ["[::1]", "[fe80::1]", "[fc00::1]"]:
            req = f"GET http://{ipv6_host}/ HTTP/1.1\r\nHost: {ipv6_host}\r\n{auth}\r\n".encode("ascii")
            resp = _send_raw_proxy_request(proxy, req)
            assert b"403 Forbidden" in resp
    finally:
        proxy.shutdown()


def test_9_cloud_metadata_destinations_are_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        auth = _make_auth_header("agent", "pass")
        req = f"GET http://169.254.169.254/latest/meta-data/ HTTP/1.1\r\nHost: 169.254.169.254\r\n{auth}\r\n".encode("ascii")
        resp = _send_raw_proxy_request(proxy, req)
        assert b"403 Forbidden" in resp
    finally:
        proxy.shutdown()


def test_10_dns_rebinding_simulation_cannot_change_pinned_socket_destination():
    # Setup target server on 127.0.0.1
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(1)
    target_port = target_server.getsockname()[1]

    target_received = []

    def target_handler():
        try:
            conn, _ = target_server.accept()
            conn.recv(1024)
            target_received.append("connected")
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            conn.close()
        except Exception:
            pass
        finally:
            target_server.close()

    threading.Thread(target=target_handler, daemon=True).start()

    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        # SecurityGateway validates and pins 127.0.0.1 for this controlled test
        with patch.object(SecurityGateway, "validate_http_target", return_value=(f"http://rebind.com:{target_port}/", ["127.0.0.1"])), \
             patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

            # Simulate DNS resolver now attempting to return an evil IP for rebind.com
            with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", target_port))]):
                auth = _make_auth_header("agent", "pass")
                req = f"GET http://rebind.com:{target_port}/ HTTP/1.1\r\nHost: rebind.com:{target_port}\r\n{auth}\r\n".encode("ascii")
                resp = _send_raw_proxy_request(proxy, req)

                # Assert that proxy connected directly to the pinned IP (127.0.0.1:target_port), ignoring DNS rebinding
                assert len(target_received) == 1
                assert b"200 OK" in resp
    finally:
        proxy.shutdown()


def test_11_mixed_public_private_dns_answers_are_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        # Mock SecurityGateway to simulate rejection due to a private IP in DNS answers
        with patch.object(SecurityGateway, "validate_http_target", side_effect=SSRFError("Host resolved to private IP: 10.0.0.5")):
            auth = _make_auth_header("agent", "pass")
            req = f"GET http://mixed.com/ HTTP/1.1\r\nHost: mixed.com\r\n{auth}\r\n".encode("ascii")
            resp = _send_raw_proxy_request(proxy, req)
            assert b"403 Forbidden" in resp
            assert b"SSRF Target Blocked" in resp
    finally:
        proxy.shutdown()


def test_12_outbound_socket_peer_verification_works():
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(1)
    target_port = target_server.getsockname()[1]

    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        mock_outbound = MagicMock()
        mock_outbound.getpeername.return_value = ("10.0.0.99", target_port)  # Peer mismatch!

        with patch.object(SecurityGateway, "validate_http_target", return_value=(f"http://example.com:{target_port}/", ["93.184.216.34"])), \
             patch.object(proxy, "_create_outbound_socket", return_value=mock_outbound):

            auth = _make_auth_header("agent", "pass")
            req = f"GET http://example.com:{target_port}/ HTTP/1.1\r\nHost: example.com:{target_port}\r\n{auth}\r\n".encode("ascii")

            resp = _send_raw_proxy_request(proxy, req)
            assert b"502 Bad Gateway" in resp
            assert b"Peer IP mismatch" in resp
    finally:
        target_server.close()
        proxy.shutdown()


def test_13_https_connect_establishes_safe_tunnel():
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(1)
    target_port = target_server.getsockname()[1]

    def target_handler():
        try:
            conn, _ = target_server.accept()
            conn.recv(1024)
            conn.sendall(b"TLS_MOCK_STREAM_BYTES")
            conn.close()
        except Exception:
            pass
        finally:
            target_server.close()

    threading.Thread(target=target_handler, daemon=True).start()

    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        with patch.object(SecurityGateway, "validate_http_target", return_value=(f"https://example.com:{target_port}", ["127.0.0.1"])), \
             patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

            auth = _make_auth_header("agent", "pass")
            req = f"CONNECT example.com:{target_port} HTTP/1.1\r\nHost: example.com:{target_port}\r\n{auth}\r\n".encode("ascii")
            resp = _send_raw_proxy_request(proxy, req)

            assert b"HTTP/1.1 200 Connection Established" in resp
    finally:
        proxy.shutdown()


def test_14_https_connect_to_private_destinations_is_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        auth = _make_auth_header("agent", "pass")
        req = f"CONNECT 192.168.1.1:443 HTTP/1.1\r\nHost: 192.168.1.1:443\r\n{auth}\r\n".encode("ascii")
        resp = _send_raw_proxy_request(proxy, req)

        assert b"403 Forbidden" in resp
        assert b"SSRF Target Blocked" in resp
    finally:
        proxy.shutdown()


def test_15_cross_origin_redirects_are_independently_validated():
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(1)
    target_port = target_server.getsockname()[1]

    def target_handler():
        try:
            conn, _ = target_server.accept()
            conn.recv(1024)
            # Send 302 Found redirect
            resp = b"HTTP/1.1 302 Found\r\nLocation: http://private-internal.lan/\r\nContent-Length: 0\r\n\r\n"
            conn.sendall(resp)
            conn.close()
        except Exception:
            pass
        finally:
            target_server.close()

    threading.Thread(target=target_handler, daemon=True).start()

    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        with patch.object(SecurityGateway, "validate_http_target", return_value=(f"http://127.0.0.1:{target_port}/", ["127.0.0.1"])), \
             patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

            auth = _make_auth_header("agent", "pass")
            req = f"GET http://127.0.0.1:{target_port}/ HTTP/1.1\r\nHost: 127.0.0.1:{target_port}\r\n{auth}\r\n".encode("ascii")
            resp = _send_raw_proxy_request(proxy, req)

            # Assert response is returned directly to client as 302
            assert b"HTTP/1.1 302 Found" in resp
            assert b"Location: http://private-internal.lan/" in resp

        # Client now attempts to follow the redirect to http://private-internal.lan/
        req_redirect_hop = f"GET http://private-internal.lan/ HTTP/1.1\r\nHost: private-internal.lan\r\n{auth}\r\n".encode("ascii")
        resp_blocked = _send_raw_proxy_request(proxy, req_redirect_hop)

        # Proxy validates the new destination independently and rejects it
        assert b"403 Forbidden" in resp_blocked
    finally:
        proxy.shutdown()


def test_16_malformed_requests_are_rejected():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()
    try:
        resp = _send_raw_proxy_request(proxy, b"INVALID_GARBAGE_REQUEST\r\n\r\n")
        assert b"400 Bad Request" in resp
    finally:
        proxy.shutdown()


def test_17_timeouts_and_client_disconnects_clean_up_sockets():
    proxy = EgressProxyServer(username="agent", password="pass", timeout_seconds=0.2)
    proxy.start()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect((proxy.host, proxy.port))
        time.sleep(0.4)
        s.close()
        time.sleep(0.1)

        with proxy._lock:
            assert len(proxy._active_sockets) == 0
    finally:
        proxy.shutdown()


def test_18_concurrent_jobs_have_independent_proxy_credentials():
    proxy_a = EgressProxyServer()
    proxy_b = EgressProxyServer()
    proxy_a.start()
    proxy_b.start()
    try:
        assert proxy_a.port != proxy_b.port
        assert proxy_a.password != proxy_b.password

        auth_a = _make_auth_header(proxy_a.username, proxy_a.password)
        req = f"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n{auth_a}\r\n".encode("ascii")
        resp_on_b = _send_raw_proxy_request(proxy_b, req)
        assert b"407 Proxy Authentication Required" in resp_on_b
    finally:
        proxy_a.shutdown()
        proxy_b.shutdown()


def test_19_proxy_shutdown_handles_outstanding_connections():
    proxy = EgressProxyServer(username="agent", password="pass")
    proxy.start()

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect((proxy.host, proxy.port))

    for _ in range(20):
        with proxy._lock:
            if len(proxy._active_sockets) >= 1:
                break
        time.sleep(0.02)

    with proxy._lock:
        assert len(proxy._active_sockets) >= 1

    proxy.shutdown()

    with proxy._lock:
        assert len(proxy._active_sockets) == 0

    s.close()


def test_20_proxy_failures_are_reported_without_leaking_secrets():
    proxy = EgressProxyServer(username="secret_user", password="super_secret_token_12345")
    proxy.start()
    try:
        repr_str = repr(proxy)
        assert "super_secret_token_12345" not in repr_str
        assert "[REDACTED]" in repr_str

        auth = _make_auth_header("secret_user", "super_secret_token_12345")
        req = f"GET http://127.0.0.1:9999/ HTTP/1.1\r\nHost: 127.0.0.1:9999\r\n{auth}\r\n".encode("ascii")
        resp = _send_raw_proxy_request(proxy, req)

        assert b"403 Forbidden" in resp
        assert b"super_secret_token_12345" not in resp
    finally:
        proxy.shutdown()


# ---------------------------------------------------------------------------
# Test Cases: Browser Security Configuration Functions
# ---------------------------------------------------------------------------

def test_chromium_security_args_generation():
    proxy = EgressProxyServer(port=8888)
    proxy._bound_port = 8888

    args = get_chromium_security_args(proxy_server=proxy)
    assert "--disable-quic" in args
    assert "--dns-prefetch-disable" in args
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in args
    assert "--proxy-server=http://127.0.0.1:8888" in args
    assert "--proxy-bypass-list=<-loopback>" in args


def test_playwright_proxy_config_generation():
    proxy = EgressProxyServer(port=9999, username="customuser", password="custompassword")
    proxy._bound_port = 9999

    cfg = get_playwright_proxy_config(proxy)
    assert cfg["server"] == "http://127.0.0.1:9999"
    assert cfg["username"] == "customuser"
    assert cfg["password"] == "custompassword"


def test_configure_browser_context_handlers():
    mock_context = MagicMock()
    configure_browser_context(mock_context, enable_websocket_blocking=True, auto_close_popups=True)

    # Verifies popup close handler registered on context
    mock_context.on.assert_called_with("page", ANY)
    # Verifies route_web_socket registered
    mock_context.route_web_socket.assert_called_with("**/*", ANY)


def test_setup_websocket_restrictions_closes_socket():
    mock_context = MagicMock()
    setup_websocket_restrictions(mock_context)

    call_args = mock_context.route_web_socket.call_args
    assert call_args is not None
    pattern, callback = call_args[0]
    assert pattern == "**/*"

    mock_ws = MagicMock()
    callback(mock_ws)
    mock_ws.close.assert_called_with(code=1008, reason="WebSocket blocked by security policy")


# ---------------------------------------------------------------------------
# Local Playwright Chromium Integration Tests (Offline Localhost Fixtures)
# ---------------------------------------------------------------------------

def test_playwright_chromium_authenticated_proxy_integration():
    """
    Spins up EgressProxyServer and a local HTTP mock destination server on loopback.
    Launches actual Playwright Chromium with get_playwright_proxy_config(proxy).
    Verifies that Chromium navigates through the authenticated proxy successfully.
    """
    from playwright.sync_api import sync_playwright

    # 1. Start local mock target server on an ephemeral port
    target_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    target_server.bind(("127.0.0.1", 0))
    target_server.listen(5)
    target_port = target_server.getsockname()[1]

    def target_handler():
        try:
            conn, _ = target_server.accept()
            conn.recv(4096)
            body = b"<html><body><h1>Exhibitor Public Directory</h1></body></html>"
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/html\r\n"
                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            conn.sendall(resp)
            conn.close()
        except Exception:
            pass
        finally:
            target_server.close()

    t_thread = threading.Thread(target=target_handler, daemon=True)
    t_thread.start()

    # 2. Start authenticated EgressProxyServer
    proxy = EgressProxyServer(username="agent-user", password="agent-secret-key-1234")
    proxy.start()

    # 3. In this test fixture, mock validate_http_target to allow the local target port for testing
    with patch.object(SecurityGateway, "validate_http_target", return_value=(f"http://127.0.0.1:{target_port}/", ["127.0.0.1"])), \
         patch("app.browser.proxy.is_safe_destination_ip", return_value=True):

        playwright_proxy = get_playwright_proxy_config(proxy)
        chromium_args = get_chromium_security_args(proxy_server=proxy)

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=chromium_args,
                proxy=playwright_proxy,
            )
            context = browser.new_context(
                ignore_https_errors=False,
            )
            configure_browser_context(context)

            page = context.new_page()
            response = page.goto(f"http://127.0.0.1:{target_port}/", wait_until="domcontentloaded", timeout=8000)

            assert response is not None
            assert response.status == 200
            content = page.content()
            assert "Exhibitor Public Directory" in content

            context.close()
            browser.close()

    proxy.shutdown()
