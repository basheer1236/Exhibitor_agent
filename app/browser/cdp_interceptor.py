"""
Milestone 4.2: CDP Fetch Interception and Resource Governor.
Coordinates CDP session lifecycle, pre-dispatch request-stage budget enforcement,
redirect-aware physical accounting, and streaming reconstruction for scripts/stylesheets.
"""

import base64
import logging
import threading
from typing import Dict, List, Optional, Set
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import CDPSession, Page

from app.browser.asset_manager import M4AssetAccountingManager
from app.core.budget import DualTrackBudget
from app.discovery.security_gateway import SecurityGateway

logger = logging.getLogger(__name__)

REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
MEDIA_RESOURCE_TYPES = {"Image", "Media", "Font"}
DATA_RESOURCE_TYPES = {"Document", "XHR", "Fetch"}
STATIC_ASSET_TYPES = {"Script", "Stylesheet"}


class CDPFetchInterceptor:
    """
    Central request and response interception engine via Chrome DevTools Protocol (CDP).
    
    Guarantees:
    1. Pre-dispatch request-budget enforcement (Data Track charges physical requests & redirect hops).
    2. Static assets (Script/Stylesheet) are governed by M4AssetAccountingManager.
    3. Media, image, and font resources are aborted with BlockedByClient (no budget charge).
    4. Two explicit paths for scripts/stylesheets:
       - Path A: Progressive chunk budget evaluation aborts oversized assets via Fetch.failRequest.
       - Path B: Accepted assets are streamed via IO.read and reconstructed via Fetch.fulfillRequest.
    5. No overlapping route handlers with Playwright HTTP routing.
    6. Independent validation of every redirect hop with configurable hop ceiling.
    7. Clean CDP session detachment and resource leak prevention.
    """

    def __init__(
        self,
        budget: DualTrackBudget,
        asset_manager: Optional[M4AssetAccountingManager] = None,
        security_gateway: Optional[SecurityGateway] = None,
        proxy_server: Optional[object] = None,
        max_redirect_hops: int = 10,
        chunk_size: int = 65536,
        allow_localhost_for_tests: bool = False,
    ):
        self.budget = budget
        self.asset_manager = asset_manager or M4AssetAccountingManager(budget=budget)
        self.security_gateway = security_gateway or SecurityGateway()
        self.proxy_server = proxy_server
        self.max_redirect_hops = max_redirect_hops
        self.chunk_size = chunk_size
        self.allow_localhost_for_tests = allow_localhost_for_tests

        self._lock = threading.RLock()
        self._page: Optional[Page] = None
        self._cdp_session: Optional[CDPSession] = None
        self._is_attached: bool = False

        # State tracking
        self._resolved_requests: Set[str] = set()
        self._open_io_handles: Set[str] = set()
        self._redirect_chains: Dict[str, str] = {}  # maps new_url -> logical_asset_id
        self._redirect_hops: Dict[str, int] = {}    # tracks hop counts per chain
        self._request_url_map: Dict[str, str] = {}  # maps req_id -> url

    # ----------------------------------------------------------------------
    # CDP Session Lifecycle
    # ----------------------------------------------------------------------

    def attach(self, page: Page) -> None:
        """
        Attaches a CDP session to the page, registers the central Fetch.requestPaused
        handler, and enables Fetch domain interception before network requests occur.
        """
        with self._lock:
            if self._is_attached:
                return

            self._page = page
            context = page.context
            self._cdp_session = context.new_cdp_session(page)

            # Register central request/response event handler
            self._cdp_session.on("Fetch.requestPaused", self._on_request_paused)
            self._cdp_session.on("Fetch.authRequired", self._on_auth_required)

            # Configure interception patterns:
            # - Request-stage interception for all URLs
            # - Response-stage interception strictly for Script and Stylesheet resources
            patterns = [
                {"urlPattern": "*", "requestStage": "Request"},
                {"urlPattern": "*", "requestStage": "Response", "resourceType": "Script"},
                {"urlPattern": "*", "requestStage": "Response", "resourceType": "Stylesheet"},
            ]
            self._cdp_session.send("Fetch.enable", {
                "patterns": patterns,
                "handleAuthRequests": True,
            })
            self._is_attached = True

            # Register page close listener for clean resource detachment
            self._page.on("close", lambda p: self.detach())

    def detach(self) -> None:
        """Cleanly disables Fetch domain, closes lingering IO handles, and detaches CDP session."""
        with self._lock:
            if not self._is_attached:
                return

            self._is_attached = False

            # Safely close any lingering open IO stream handles
            for handle in list(self._open_io_handles):
                try:
                    if self._cdp_session:
                        self._cdp_session.send("IO.close", {"handle": handle})
                except Exception:
                    pass
            self._open_io_handles.clear()

            # Disable Fetch domain
            try:
                if self._cdp_session:
                    self._cdp_session.send("Fetch.disable", {})
            except Exception:
                pass

            # Detach CDP session
            try:
                if self._cdp_session:
                    self._cdp_session.detach()
            except Exception:
                pass

            self._cdp_session = None
            self._page = None

    # ----------------------------------------------------------------------
    # Central Request & Response Handler
    # ----------------------------------------------------------------------

    def _on_request_paused(self, event: dict) -> None:
        """Central event dispatcher for CDP Fetch.requestPaused."""
        req_id = event.get("requestId", "")
        if not req_id:
            return

        stage = "response" if "responseStatusCode" in event else "request"
        stage_key = f"{req_id}:{stage}"

        with self._lock:
            # Prevent duplicate handling of the same paused request stage
            if stage_key in self._resolved_requests:
                return

        # Check if event is at Response stage or Request stage
        if "responseStatusCode" in event:
            self._handle_response_stage(event)
        else:
            self._handle_request_stage(event)

    def _on_auth_required(self, event: dict) -> None:
        """Handles HTTP 407 Proxy Authentication challenges via CDP Fetch.continueWithAuth."""
        req_id = event.get("requestId", "")
        if not req_id or not self._cdp_session:
            return

        if self.proxy_server and hasattr(self.proxy_server, "username") and hasattr(self.proxy_server, "password"):
            try:
                self._cdp_session.send("Fetch.continueWithAuth", {
                    "requestId": req_id,
                    "authChallengeResponse": {
                        "response": "ProvideCredentials",
                        "username": self.proxy_server.username,
                        "password": self.proxy_server.password,
                    },
                })
            except Exception as exc:
                logger.debug("Fetch.continueWithAuth failed: %s", exc)
        else:
            try:
                self._cdp_session.send("Fetch.continueWithAuth", {
                    "requestId": req_id,
                    "authChallengeResponse": {"response": "Default"},
                })
            except Exception as exc:
                logger.debug("Fetch.continueWithAuth default failed: %s", exc)

    # ----------------------------------------------------------------------
    # Pre-Dispatch Request Stage Handling
    # ----------------------------------------------------------------------

    def _handle_request_stage(self, event: dict) -> None:
        """
        Enforces pre-dispatch security validation and budget reservation
        before allowing a request to leave Chromium.
        """
        req_id = event["requestId"]
        req_data = event.get("request", {})
        url = req_data.get("url", "")
        resource_type = event.get("resourceType", "")

        with self._lock:
            self._request_url_map[req_id] = url

        # 1. Allow browser-internal schemes without budget charges
        if url.startswith(("data:", "blob:", "about:", "javascript:")):
            self._continue_request(req_id)
            return

        # 2. Block heavy media, images, and fonts without charging budget
        if resource_type in MEDIA_RESOURCE_TYPES:
            logger.debug("Blocking media resource (%s): %s", resource_type, url)
            self._fail_request(req_id, "BlockedByClient")
            return

        # 3. Security Gateway Destination Validation
        if not self._validate_target_url(url):
            logger.warning("SSRF Security Boundary blocked request: %s", url)
            self._fail_request(req_id, "AccessDenied")
            return

        # 4. Static Bundle Assets (Script / Stylesheet)
        if resource_type in STATIC_ASSET_TYPES or any(url.lower().endswith(ext) for ext in [".js", ".mjs", ".css"]):
            # Determine logical asset ID (reuse existing if this was a redirect hop)
            with self._lock:
                logical_asset_id = self._redirect_chains.get(url) or f"asset_{req_id}"

            # Reserve asset count in M4AssetAccountingManager
            reserved = self.asset_manager.reserve_asset(
                logical_asset_id=logical_asset_id,
                request_id=req_id,
                url=url,
                resource_type=resource_type or "Script",
            )
            if not reserved:
                logger.info("Static asset count budget exhausted. Aborting script/style: %s", url)
                self._fail_request(req_id, "BlockedByClient")
                return

            self._continue_request(req_id)
            return

        # 5. Data Track Resources (Document navigation, XHR, Fetch, API)
        # Pre-dispatch Data Track charge: 1 physical request = 1 Data Track unit
        if not self.budget.record_data_request():
            logger.warning("Data Track request budget exhausted. Aborting request: %s", url)
            self._fail_request(req_id, "AddressUnreachable")
            return

        self._continue_request(req_id)

    # ----------------------------------------------------------------------
    # Response Stage Handling (Streaming & Reconstruction)
    # ----------------------------------------------------------------------

    def _handle_response_stage(self, event: dict) -> None:
        """
        Handles response-stage intercepted Script and Stylesheet payloads:
        - Detects redirects (301-308) and validates redirect destinations independently.
        - Streams non-redirect assets through takeResponseBodyAsStream.
        - Implements Path A (progressive quota abort) and Path B (response reconstruction).
        """
        req_id = event["requestId"]
        status = event.get("responseStatusCode", 200)
        req_data = event.get("request", {})
        url = req_data.get("url", "")
        response_headers = event.get("responseHeaders", [])

        # 1. Handle HTTP Redirects (301, 302, 303, 307, 308)
        if status in REDIRECT_STATUS_CODES:
            self._handle_redirect_response(event, req_id, url, response_headers)
            return

        # 2. Non-redirect Script/Stylesheet response streaming
        logical_asset_id = self.asset_manager.get_logical_asset_id(req_id) or f"asset_{req_id}"
        self._stream_and_reconstruct_asset(event, req_id, status, response_headers, logical_asset_id)

    def _handle_redirect_response(
        self,
        event: dict,
        req_id: str,
        current_url: str,
        response_headers: list,
    ) -> None:
        """
        Validates redirect responses without streaming body:
        - Parses Location header and resolves absolute redirect destination.
        - Validates destination with SecurityGateway.
        - Enforces maximum redirect hop ceiling.
        - Preserves asset lifecycle across redirects.
        """
        # Extract Location header
        location = None
        for hdr in response_headers:
            if hdr.get("name", "").lower() == "location":
                location = hdr.get("value")
                break

        if not location:
            logger.warning("Redirect response missing Location header: %s", current_url)
            self._fail_request(req_id, "Failed", stage="response")
            return

        redirect_target_url = urljoin(current_url, location)

        # Enforce redirect hop ceiling
        chain_key = current_url
        with self._lock:
            current_hops = self._redirect_hops.get(chain_key, 0) + 1
            if current_hops > self.max_redirect_hops:
                logger.warning("Redirect hop limit exceeded (%d hops): %s", current_hops, redirect_target_url)
                self._fail_request(req_id, "AccessDenied", stage="response")
                return
            self._redirect_hops[redirect_target_url] = current_hops

            # Preserve asset identity across redirects
            logical_asset_id = self.asset_manager.get_logical_asset_id(req_id)
            if logical_asset_id:
                self._redirect_chains[redirect_target_url] = logical_asset_id

        # Validate redirect destination independently
        if not self._validate_target_url(redirect_target_url):
            logger.warning("Redirect destination failed SSRF check: %s", redirect_target_url)
            self._fail_request(req_id, "AccessDenied", stage="response")
            return

        # Continue redirect response to allow Chromium to issue subsequent request
        self._continue_request(req_id, stage="response")

    def _stream_and_reconstruct_asset(
        self,
        event: dict,
        req_id: str,
        status: int,
        response_headers: list,
        logical_asset_id: str,
    ) -> None:
        """
        Implements Path A (quota abort) and Path B (asset reconstruction)
        using CDP takeResponseBodyAsStream and IO.read/close.
        """
        if not self._cdp_session:
            return

        stream_handle = None
        try:
            stream_res = self._cdp_session.send("Fetch.takeResponseBodyAsStream", {"requestId": req_id})
            stream_handle = stream_res.get("stream")
            if stream_handle:
                with self._lock:
                    self._open_io_handles.add(stream_handle)
        except Exception as exc:
            logger.debug("Fetch.takeResponseBodyAsStream failed: %s", exc)
            self.asset_manager.finalize_asset(logical_asset_id, success=False)
            return

        chunks: List[bytes] = []
        path_a_exceeded = False

        try:
            while True:
                read_res = self._cdp_session.send("IO.read", {
                    "handle": stream_handle,
                    "size": self.chunk_size,
                })
                data = read_res.get("data", "")
                is_b64 = read_res.get("base64Encoded", False)
                eof = read_res.get("eof", False)

                if is_b64:
                    raw_chunk = base64.b64decode(data)
                elif isinstance(data, str):
                    raw_chunk = data.encode("utf-8")
                else:
                    raw_chunk = bytes(data)

                chunk_len = len(raw_chunk)
                if chunk_len > 0:
                    # Evaluate chunk against shared asset budget progressively
                    if not self.asset_manager.admit_chunk(logical_asset_id, chunk_len):
                        # PATH A: Asset exceeds budget!
                        path_a_exceeded = True
                        break
                    chunks.append(raw_chunk)

                if eof:
                    break

        except Exception as read_exc:
            logger.debug("Exception during IO.read stream: %s", read_exc)
            path_a_exceeded = True
        finally:
            # Clean up IO handle safely (failure in IO.close must not prevent resolution)
            if stream_handle:
                with self._lock:
                    self._open_io_handles.discard(stream_handle)
                try:
                    self._cdp_session.send("IO.close", {"handle": stream_handle})
                except Exception as io_exc:
                    logger.debug("IO.close failed (ignored as non-fatal): %s", io_exc)

        # ------------------------------------------------------------------
        # PATH A — Asset exceeds budget
        # ------------------------------------------------------------------
        if path_a_exceeded:
            self._fail_request(req_id, "BlockedByClient", stage="response")
            # Finalize asset committing partial admitted bytes
            self.asset_manager.finalize_asset(logical_asset_id, success=False)
            return

        # ------------------------------------------------------------------
        # PATH B — Asset accepted
        # ------------------------------------------------------------------
        # Finalize asset in budget
        finalized = self.asset_manager.finalize_asset(logical_asset_id, success=True)
        if not finalized:
            # Budget check failed on final commit
            self._fail_request(req_id, "BlockedByClient", stage="response")
            return

        full_body = b"".join(chunks)
        b64_body = base64.b64encode(full_body).decode("ascii")

        try:
            self._cdp_session.send("Fetch.fulfillRequest", {
                "requestId": req_id,
                "responseCode": status,
                "responseHeaders": response_headers,
                "body": b64_body,
            })
            with self._lock:
                self._resolved_requests.add(f"{req_id}:response")
                self._resolved_requests.add(f"{req_id}:request")
        except Exception as fulfill_exc:
            logger.debug("Fetch.fulfillRequest failed: %s", fulfill_exc)

    # ----------------------------------------------------------------------
    # Helper Dispatch Commands & Resolution Tracking
    # ----------------------------------------------------------------------

    def _continue_request(self, req_id: str, stage: str = "request") -> None:
        """Dispatches Fetch.continueRequest and marks request stage resolved."""
        stage_key = f"{req_id}:{stage}"
        with self._lock:
            if stage_key in self._resolved_requests:
                return
            self._resolved_requests.add(stage_key)
            if stage == "response":
                self._resolved_requests.add(f"{req_id}:request")

        try:
            if self._cdp_session:
                self._cdp_session.send("Fetch.continueRequest", {"requestId": req_id})
        except Exception as exc:
            logger.debug("Fetch.continueRequest failed for %s: %s", req_id, exc)

    def _fail_request(self, req_id: str, error_reason: str = "Failed", stage: str = "request") -> None:
        """Dispatches Fetch.failRequest and marks request completely resolved."""
        stage_key = f"{req_id}:{stage}"
        with self._lock:
            if stage_key in self._resolved_requests:
                return
            self._resolved_requests.add(stage_key)
            self._resolved_requests.add(f"{req_id}:request")
            self._resolved_requests.add(f"{req_id}:response")

        try:
            if self._cdp_session:
                self._cdp_session.send("Fetch.failRequest", {
                    "requestId": req_id,
                    "errorReason": error_reason,
                })
        except Exception as exc:
            logger.debug("Fetch.failRequest failed for %s: %s", req_id, exc)

    def _validate_target_url(self, url: str) -> bool:
        """Validates target URL against SecurityGateway SSRF boundaries."""
        if self.allow_localhost_for_tests:
            parsed = urlsplit(url)
            if parsed.hostname in {"127.0.0.1", "localhost"}:
                return True

        is_safe, _ = self.security_gateway.validate_browser_subresource(url)
        return is_safe
