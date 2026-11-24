"""
Practical Unified Security Gateway.
Reuses existing SSRF protection and DNS validation from app/guardrails/url.py
to provide parity across standard HTTP fetching, Playwright navigations, and iframes.

HONEST ARCHITECTURAL LIMITATION NOTICE:
Playwright Chromium uses Chromium's internal network stack. While this SecurityGateway
enforces pre-flight URL validation, scheme restrictions, and route-interception host checks,
it cannot enforce OS-level socket peer pinning inside Chromium's C++ processes. True socket
peer pinning is strictly guaranteed by SafeDNSAdapter in our Python requests HTTP stack.
"""

from typing import Tuple, List, Optional
from urllib.parse import urlsplit, urljoin
import ipaddress

from app.guardrails.url import (
    validate_url,
    resolve_and_validate_host,
    is_safe_destination_ip,
    INTERNAL_HOST_SUFFIXES,
    SecurityError,
    SSRFError,
    InvalidURLError,
)


class SecurityGateway:
    """
    Unified security validator coordinating SSRF and URL validation policies
    across both the HTTP layer and the Playwright browser layer without proxy overhead.
    """

    ALLOWED_SCHEMES = {"http", "https"}
    ALLOWED_BROWSER_INTERNAL_SCHEMES = {"data", "blob", "about"}
    DANGEROUS_SCHEMES = {"file", "ftp", "javascript", "vbscript", "gopher", "ldap"}

    @classmethod
    def validate_http_target(
        cls,
        url: str,
        allowed_ports: Optional[set[int]] = None,
    ) -> Tuple[str, List[str]]:
        """
        Validates an untrusted HTTP destination:
        1. Validates canonical URL structure, scheme, and port.
        2. Resolves destination hostname and verifies 100% of resolved IPs are safe.
        Returns (canonical_url, resolved_ips).
        """
        canonical_url = validate_url(url, allowed_ports=allowed_ports)
        parsed = urlsplit(canonical_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        resolved_ips = resolve_and_validate_host(parsed.hostname, port=port)
        return canonical_url, resolved_ips

    @classmethod
    def validate_browser_navigation(
        cls,
        url: str,
        allowed_ports: Optional[set[int]] = None,
    ) -> str:
        """
        Pre-flight validation for Playwright page.goto() navigation targets.
        Ensures the URL is syntactically valid, uses an allowed web scheme,
        and does not resolve to private, loopback, link-local, or cloud metadata ranges.
        Returns the validated canonical URL string.
        """
        if not url or not isinstance(url, str):
            raise InvalidURLError("Browser navigation URL must be a non-empty string.")

        canonical_url, _ = cls.validate_http_target(url, allowed_ports=allowed_ports)
        return canonical_url

    @classmethod
    def validate_browser_subresource(
        cls,
        request_url: str,
        resource_type: str = "xhr",
    ) -> Tuple[bool, str]:
        """
        Runtime route validation hook for Playwright page.route("**/*").
        Determines whether a subresource request is safe to continue.
        Returns (is_safe, reason).
        """
        if not request_url or not isinstance(request_url, str):
            return False, "EMPTY_OR_INVALID_URL"

        # 1. Allow safe internal browser schemes
        parsed = urlsplit(request_url.strip())
        scheme = (parsed.scheme or "").lower()

        if scheme in cls.ALLOWED_BROWSER_INTERNAL_SCHEMES:
            return True, f"ALLOWED_INTERNAL_SCHEME:{scheme}"

        if scheme in cls.DANGEROUS_SCHEMES:
            return False, f"BLOCKED_DANGEROUS_SCHEME:{scheme}"

        if scheme not in cls.ALLOWED_SCHEMES:
            return False, f"DISALLOWED_SCHEME:{scheme}"

        # 2. Check hostname for obvious internal names
        hostname = (parsed.hostname or "").lower().strip(".")
        if not hostname:
            return False, "MISSING_HOSTNAME"

        for suffix in INTERNAL_HOST_SUFFIXES:
            if hostname == suffix.lstrip(".") or hostname.endswith(suffix):
                return False, f"BLOCKED_INTERNAL_SUFFIX:{hostname}"

        # 3. Destination IP check (resolves and validates against IANA denial registry)
        port = parsed.port or (443 if scheme == "https" else 80)
        try:
            # IP literal fast-path
            try:
                ip_obj = ipaddress.ip_address(hostname)
                if not is_safe_destination_ip(ip_obj):
                    return False, f"BLOCKED_PRIVATE_IP:{hostname}"
                return True, "SAFE_DESTINATION_IP"
            except ValueError:
                pass

            # Hostname DNS resolution
            resolve_and_validate_host(hostname, port=port)
            return True, "SAFE_DESTINATION"
        except SecurityError as sec_err:
            return False, f"SSRF_POLICY_VIOLATION:{sec_err}"
        except Exception as exc:
            return False, f"RESOLUTION_FAILURE:{exc}"

    @classmethod
    def validate_iframe_target(
        cls,
        iframe_src: str,
        parent_url: str,
    ) -> Tuple[bool, str]:
        """
        Validates candidate iframe source targets before extraction or frame switching.
        Resolves relative paths against the parent URL base.
        Returns (is_safe, resolved_url).
        """
        if not iframe_src or not isinstance(iframe_src, str):
            return False, ""

        clean_src = iframe_src.strip()
        if clean_src.startswith(("javascript:", "about:", "data:")):
            return False, ""

        full_url = urljoin(parent_url, clean_src)
        try:
            canonical_url, _ = cls.validate_http_target(full_url)
            return True, canonical_url
        except SecurityError:
            return False, ""
        except Exception:
            return False, ""
