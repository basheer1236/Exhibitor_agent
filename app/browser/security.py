"""
Browser security configuration and policy manager.
Provides hardened Chromium launch arguments, Playwright proxy configuration,
ephemeral context isolation, popup controls, and WebSocket restrictions.
"""

import logging
from typing import Any, Dict, List, Optional
from app.browser.proxy import EgressProxyServer

logger = logging.getLogger("universal_exhibitor.browser.security")

# Base recommended Chromium security hardening flags
DEFAULT_CHROMIUM_SECURITY_ARGS = [
    "--disable-quic",
    "--dns-prefetch-disable",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-background-networking",
    "--disable-default-apps",
    "--disable-dev-shm-usage",
]


def get_chromium_security_args(
    proxy_server: Optional[EgressProxyServer] = None,
    extra_args: Optional[List[str]] = None,
    allow_sandbox: bool = True,
) -> List[str]:
    """
    Constructs hardened Chromium launch arguments.
    Enforces proxy routing, disables QUIC and non-proxied WebRTC UDP,
    disables speculative DNS prefetching, and overrides loopback proxy bypass.
    """
    args = list(DEFAULT_CHROMIUM_SECURITY_ARGS)

    if proxy_server is not None:
        args.append(f"--proxy-server={proxy_server.proxy_url}")
        # Override Chromium's implicit localhost/loopback bypass: force loopback through proxy
        args.append("--proxy-bypass-list=<-loopback>")

    if not allow_sandbox:
        args.append("--no-sandbox")

    if extra_args:
        for arg in extra_args:
            if arg not in args:
                args.append(arg)

    return args


def get_playwright_proxy_config(proxy_server: EgressProxyServer) -> Dict[str, str]:
    """
    Returns Playwright proxy configuration dictionary with standard HTTP Basic credentials.
    """
    return proxy_server.get_playwright_proxy_config()


def configure_browser_context(
    context: Any,
    enable_websocket_blocking: bool = True,
    auto_close_popups: bool = True,
) -> None:
    """
    Applies security policies to an active Playwright BrowserContext:
    - Automatically closes popup windows/tabs.
    - Registers context-wide WebSocket blocking.
    """
    if auto_close_popups:
        # Prevent secondary popups and new windows from escaping controls
        try:
            def _on_new_page(page):
                # Auto-close popup/secondary pages created by window.open / target="_blank"
                # Keep the primary page intact if only 1 page exists
                try:
                    pages = getattr(context, "pages", [])
                    if len(pages) > 1 and page != pages[0]:
                        page.close()
                except Exception:
                    pass

            context.on("page", _on_new_page)
        except Exception as exc:
            logger.debug("Failed to bind popup close handler: %s", exc)

    if enable_websocket_blocking:
        setup_websocket_restrictions(context)


def setup_websocket_restrictions(context: Any) -> None:
    """
    Blocks WebSocket connections across all pages in the BrowserContext using
    supported Playwright route_web_socket API and request upgrade filters.
    """
    # 1. Use Playwright route_web_socket API if available (Playwright >= 1.48)
    if hasattr(context, "route_web_socket"):
        try:
            context.route_web_socket(
                "**/*",
                lambda ws: ws.close(code=1008, reason="WebSocket blocked by security policy")
            )
        except Exception as exc:
            logger.debug("route_web_socket binding failed: %s", exc)

    # 2. Also register route abort on HTTP Upgrade: websocket requests as secondary fallback
    if hasattr(context, "route"):
        def handle_ws_route(route):
            req = route.request
            headers = req.headers or {}
            upgrade = headers.get("upgrade", "").lower()
            if upgrade == "websocket" or getattr(req, "resource_type", "") == "websocket":
                try:
                    route.abort("blockedbyclient")
                    return
                except Exception:
                    pass
            try:
                route.continue_()
            except Exception:
                pass

        try:
            context.route("**/*", handle_ws_route)
        except Exception as exc:
            logger.debug("context.route fallback binding failed: %s", exc)
