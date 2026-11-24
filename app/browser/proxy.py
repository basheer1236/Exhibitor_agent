"""
Controlled local HTTP/HTTPS forward egress proxy.
Enforces strict HTTP Basic authentication, DNS resolution, IP deny-lists,
socket peer pinning, and HTTPS CONNECT tunneling for browser automation.
"""

import base64
import hmac
import ipaddress
import logging
import select
import secrets
import socket
import threading
from typing import Optional, Set, Tuple
from urllib.parse import urlsplit, urlunsplit

from app.discovery.security_gateway import SecurityGateway
from app.guardrails.url import (
    SecurityError,
    SSRFError,
    InvalidURLError,
    RestrictedPortError,
    is_safe_destination_ip,
)

logger = logging.getLogger("universal_exhibitor.browser.proxy")

# Default connection and operational timeout
DEFAULT_PROXY_TIMEOUT_SECONDS = 15.0


class ProxyAuthenticationError(SecurityError):
    """Raised when client fails proxy authentication."""
    pass


class EgressProxyServer:
    """
    In-process loopback egress proxy for browser isolation.
    Binds to 127.0.0.1 on an OS-assigned ephemeral port, enforces HTTP Basic proxy
    authentication with an ephemeral secret, pins all outbound TCP connections
    to verified public IPs via SecurityGateway, and prevents SSRF/DNS rebinding.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        username: str = "agent-egress",
        password: Optional[str] = None,
        timeout_seconds: float = DEFAULT_PROXY_TIMEOUT_SECONDS,
        security_gateway: type[SecurityGateway] = SecurityGateway,
    ):
        self.host = host
        self.requested_port = port
        self.username = username
        self.password = password or secrets.token_urlsafe(32)
        self.timeout_seconds = timeout_seconds
        self.security_gateway = security_gateway

        self._server_sock: Optional[socket.socket] = None
        self._bound_port: Optional[int] = None
        self._is_running = False
        self._listen_thread: Optional[threading.Thread] = None
        self._active_sockets: Set[socket.socket] = set()
        self._lock = threading.Lock()

    @property
    def port(self) -> int:
        if self._bound_port is None:
            raise RuntimeError("Proxy server is not running or bound to a port.")
        return self._bound_port

    @property
    def proxy_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def get_playwright_proxy_config(self) -> dict:
        """Returns proxy configuration dict formatted for Playwright browser launch/context."""
        return {
            "server": self.proxy_url,
            "username": self.username,
            "password": self.password,
        }

    def start(self) -> None:
        """Starts the proxy server on 127.0.0.1 with an ephemeral port."""
        if self._is_running:
            return

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.requested_port))
        sock.listen(128)
        self._server_sock = sock
        self._bound_port = sock.getsockname()[1]
        self._is_running = True

        self._listen_thread = threading.Thread(
            target=self._accept_loop,
            name=f"EgressProxy-{self._bound_port}",
            daemon=True,
        )
        self._listen_thread.start()
        logger.info("Egress proxy started on %s:%d", self.host, self._bound_port)

    def shutdown(self) -> None:
        """Stops the proxy server and terminates all active connections."""
        self._is_running = False

        if self._server_sock:
            try:
                self._server_sock.close()
            except Exception:
                pass
            self._server_sock = None

        with self._lock:
            for s in list(self._active_sockets):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    s.close()
                except Exception:
                    pass
            self._active_sockets.clear()

        if self._listen_thread and self._listen_thread.is_alive():
            self._listen_thread.join(timeout=2.0)
        self._listen_thread = None
        logger.info("Egress proxy shut down successfully.")

    # Context manager support
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.shutdown()

    def __repr__(self) -> str:
        port_str = str(self._bound_port) if self._bound_port else "unbound"
        return f"<EgressProxyServer host={self.host} port={port_str} username={self.username} password=[REDACTED]>"

    # -------------------------------------------------------------
    # Internal Connection & Protocol Handling
    # -------------------------------------------------------------

    def _accept_loop(self) -> None:
        while self._is_running and self._server_sock:
            try:
                client_sock, client_addr = self._server_sock.accept()
            except (socket.error, OSError):
                break

            client_sock.settimeout(self.timeout_seconds)
            with self._lock:
                self._active_sockets.add(client_sock)

            t = threading.Thread(
                target=self._handle_client,
                args=(client_sock,),
                name=f"EgressProxyClient-{client_addr}",
                daemon=True,
            )
            t.start()

    def _handle_client(self, client_sock: socket.socket) -> None:
        outbound_sock: Optional[socket.socket] = None
        try:
            raw_req = self._read_headers(client_sock)
            if not raw_req:
                return

            req_line, headers = self._parse_request(raw_req)
            if not req_line:
                self._send_error(client_sock, 400, "Bad Request", "Malformed request line.")
                return

            parts = req_line.split()
            if len(parts) != 3:
                self._send_error(client_sock, 400, "Bad Request", "Invalid HTTP request syntax.")
                return

            method, target, http_version = parts[0].upper(), parts[1], parts[2]

            # 1. Enforce Proxy Authentication
            if not self._authenticate_client(headers):
                self._send_auth_required(client_sock)
                return

            # Strip proxy credentials before any forwarding
            sanitized_headers = {
                k: v for k, v in headers.items()
                if k.lower() not in {"proxy-authorization", "proxy-connection"}
            }

            # 2. Handle HTTPS CONNECT Tunnelling
            if method == "CONNECT":
                outbound_sock = self._handle_connect(client_sock, target)
                return

            # 3. Handle Standard HTTP Forwarding
            outbound_sock = self._handle_http_forward(
                client_sock, method, target, http_version, sanitized_headers
            )

        except Exception as exc:
            logger.debug("Exception in client handling: %s", exc)
        finally:
            with self._lock:
                self._active_sockets.discard(client_sock)
                if outbound_sock:
                    self._active_sockets.discard(outbound_sock)
            try:
                client_sock.close()
            except Exception:
                pass
            if outbound_sock:
                try:
                    outbound_sock.close()
                except Exception:
                    pass

    def _read_headers(self, sock: socket.socket) -> bytes:
        """Reads HTTP headers up to the CRLF CRLF delimiter."""
        buffer = bytearray()
        while b"\r\n\r\n" not in buffer and b"\n\n" not in buffer:
            if len(buffer) > 65536:
                raise ValueError("HTTP headers exceeded maximum limit of 64 KB.")
            chunk = sock.recv(4096)
            if not chunk:
                break
            buffer.extend(chunk)
        return bytes(buffer)

    def _parse_request(self, raw_data: bytes) -> Tuple[Optional[str], dict]:
        """Parses raw HTTP bytes into (request_line, header_dict)."""
        text = raw_data.decode("iso-8859-1", errors="replace")
        lines = text.splitlines()
        if not lines:
            return None, {}

        request_line = lines[0].strip()
        headers = {}
        for line in lines[1:]:
            line = line.strip()
            if not line:
                break
            if ":" in line:
                key, val = line.split(":", 1)
                headers[key.strip()] = val.strip()

        return request_line, headers

    def _authenticate_client(self, headers: dict) -> bool:
        """Validates HTTP Basic proxy credentials using constant-time comparison."""
        auth_header = None
        for k, v in headers.items():
            if k.lower() == "proxy-authorization":
                auth_header = v
                break

        if not auth_header:
            return False

        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            return False

        try:
            decoded = base64.b64decode(parts[1]).decode("utf-8", errors="replace")
            if ":" not in decoded:
                return False
            user, pwd = decoded.split(":", 1)
        except Exception:
            return False

        user_match = hmac.compare_digest(user.encode("utf-8"), self.username.encode("utf-8"))
        pwd_match = hmac.compare_digest(pwd.encode("utf-8"), self.password.encode("utf-8"))
        return user_match and pwd_match

    def _send_auth_required(self, sock: socket.socket) -> None:
        msg = (
            "HTTP/1.1 407 Proxy Authentication Required\r\n"
            'Proxy-Authenticate: Basic realm="UniversalExhibitorEgress"\r\n'
            "Content-Type: text/plain\r\n"
            "Content-Length: 31\r\n"
            "Connection: close\r\n"
            "\r\n"
            "Proxy Authentication Required.\r\n"
        )
        try:
            sock.sendall(msg.encode("ascii"))
        except Exception:
            pass

    def _send_error(self, sock: socket.socket, code: int, status: str, message: str) -> None:
        body = f"Proxy Error: {message}\r\n"
        resp = (
            f"HTTP/1.1 {code} {status}\r\n"
            "Content-Type: text/plain\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "\r\n"
            f"{body}"
        )
        try:
            sock.sendall(resp.encode("ascii"))
        except Exception:
            pass

    def _create_outbound_socket(self, family: int) -> socket.socket:
        """Factory method to create an outbound TCP socket with timeout."""
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout_seconds)
        return sock

    # -------------------------------------------------------------
    # HTTPS CONNECT Handling
    # -------------------------------------------------------------

    def _handle_connect(self, client_sock: socket.socket, target: str) -> Optional[socket.socket]:
        """
        Handles HTTPS CONNECT tunneling:
        1. Validates host and port against SecurityGateway.
        2. Pins the outbound socket to a verified safe public IP address.
        3. Returns 200 Connection Established to client.
        4. Relays bidirectional TLS bytes without intercepting or terminating TLS.
        """
        if ":" in target:
            host, port_str = target.rsplit(":", 1)
            try:
                port = int(port_str)
            except ValueError:
                self._send_error(client_sock, 400, "Bad Request", "Invalid port in CONNECT target.")
                return None
        else:
            host = target
            port = 443

        # Validate destination target through SecurityGateway
        try:
            canonical_url, resolved_ips = self.security_gateway.validate_http_target(f"https://{host}:{port}")
        except (SecurityError, SSRFError, InvalidURLError, RestrictedPortError) as sec_exc:
            self._send_error(client_sock, 403, "Forbidden", f"SSRF Target Blocked: {sec_exc}")
            return None
        except Exception as exc:
            self._send_error(client_sock, 502, "Bad Gateway", f"DNS Resolution Error: {exc}")
            return None

        if not resolved_ips:
            self._send_error(client_sock, 502, "Bad Gateway", "No resolved IP addresses.")
            return None

        # Socket Pinning: Select approved public IP and connect directly
        pinned_ip = resolved_ips[0]

        # Double check IP address safety
        try:
            ip_obj = ipaddress.ip_address(pinned_ip)
            if not is_safe_destination_ip(ip_obj):
                self._send_error(client_sock, 403, "Forbidden", f"Blocked unsafe destination IP: {pinned_ip}")
                return None
        except ValueError:
            self._send_error(client_sock, 403, "Forbidden", f"Invalid destination IP: {pinned_ip}")
            return None

        # Dial outbound socket directly to pinned IP
        family = socket.AF_INET6 if ":" in pinned_ip else socket.AF_INET
        outbound_sock = self._create_outbound_socket(family)

        with self._lock:
            self._active_sockets.add(outbound_sock)

        try:
            outbound_sock.connect((pinned_ip, port))
            # Verify peer connection matches the pinned IP
            peer_ip = outbound_sock.getpeername()[0]
            if peer_ip != pinned_ip:
                outbound_sock.close()
                self._send_error(client_sock, 502, "Bad Gateway", "Peer IP mismatch during socket pinning.")
                return None
        except Exception as exc:
            self._send_error(client_sock, 504, "Gateway Timeout", f"Failed to connect to destination: {exc}")
            return None

        # Tunnel Established
        try:
            client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        except Exception:
            return outbound_sock

        # Relay raw byte stream bidirectionally
        self._relay_bidirectional(client_sock, outbound_sock)
        return outbound_sock

    # -------------------------------------------------------------
    # Standard HTTP Forward Handling
    # -------------------------------------------------------------

    def _handle_http_forward(
        self,
        client_sock: socket.socket,
        method: str,
        target: str,
        http_version: str,
        headers: dict,
    ) -> Optional[socket.socket]:
        """
        Handles plain HTTP proxy requests:
        1. Validates destination target URL against SecurityGateway.
        2. Dials outbound socket directly to pinned public IP.
        3. Forwards sanitized HTTP request without proxy headers.
        4. Streams response directly to client (does not follow redirects internally).
        """
        # Determine destination URL
        if target.startswith(("http://", "https://")):
            dest_url = target
        else:
            host_hdr = headers.get("Host", "")
            if not host_hdr:
                self._send_error(client_sock, 400, "Bad Request", "Missing Host header.")
                return None
            dest_url = f"http://{host_hdr}{target}"

        try:
            canonical_url, resolved_ips = self.security_gateway.validate_http_target(dest_url)
        except (SecurityError, SSRFError, InvalidURLError, RestrictedPortError) as sec_exc:
            self._send_error(client_sock, 403, "Forbidden", f"SSRF Target Blocked: {sec_exc}")
            return None
        except Exception as exc:
            self._send_error(client_sock, 502, "Bad Gateway", f"Resolution Error: {exc}")
            return None

        if not resolved_ips:
            self._send_error(client_sock, 502, "Bad Gateway", "No resolved IP addresses.")
            return None

        parsed_url = urlsplit(canonical_url)
        port = parsed_url.port or 80
        pinned_ip = resolved_ips[0]

        family = socket.AF_INET6 if ":" in pinned_ip else socket.AF_INET
        outbound_sock = self._create_outbound_socket(family)

        with self._lock:
            self._active_sockets.add(outbound_sock)

        try:
            outbound_sock.connect((pinned_ip, port))
            peer_ip = outbound_sock.getpeername()[0]
            if peer_ip != pinned_ip:
                outbound_sock.close()
                self._send_error(client_sock, 502, "Bad Gateway", "Peer IP mismatch during socket pinning.")
                return None
        except Exception as exc:
            self._send_error(client_sock, 504, "Gateway Timeout", f"Failed to connect: {exc}")
            return None

        # Build relative path for outbound request
        req_path = urlunsplit(("", "", parsed_url.path or "/", parsed_url.query, ""))
        outbound_req = f"{method} {req_path} {http_version}\r\n"
        for k, v in headers.items():
            outbound_req += f"{k}: {v}\r\n"
        outbound_req += "\r\n"

        try:
            outbound_sock.sendall(outbound_req.encode("iso-8859-1"))
        except Exception:
            return outbound_sock

        # Stream response back to client
        self._relay_bidirectional(client_sock, outbound_sock)
        return outbound_sock

    def _relay_bidirectional(self, sock_a: socket.socket, sock_b: socket.socket) -> None:
        """Relays raw byte buffers bidirectionally between two sockets until EOF or timeout."""
        sockets = [sock_a, sock_b]
        while self._is_running:
            try:
                readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
            except (select.error, socket.error):
                break

            if exceptional:
                break

            if not readable:
                continue

            for s in readable:
                other = sock_b if s is sock_a else sock_a
                try:
                    data = s.recv(65536)
                    if not data:
                        return
                    other.sendall(data)
                except (socket.error, OSError):
                    return
