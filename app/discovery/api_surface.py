"""
API surface scanner and canonical origin-trust boundary.
Discovers and scores candidate JSON endpoints from HTML, scripts, and attributes
without blind querying or cross-origin credential leakage.
"""

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit

from app.guardrails.url import (
    INTERNAL_HOST_SUFFIXES,
    InvalidURLError,
    SecurityError,
    validate_url,
)


class EndpointEvidenceSource(str, Enum):
    DATA_ATTRIBUTE = "DATA_ATTRIBUTE"
    INLINE_FETCH_SCRIPT = "INLINE_FETCH"
    AJAX_CONFIG_OBJECT = "AJAX_CONFIG"
    EMBEDDED_JSON_KEY = "EMBEDDED_JSON"
    HEURISTIC_URL_STRING = "HEURISTIC_URL"


@dataclass
class EndpointCandidate:
    url: str
    score: float = 0.0
    source: EndpointEvidenceSource = EndpointEvidenceSource.HEURISTIC_URL_STRING
    evidence_tokens: list[str] = field(default_factory=list)
    has_pagination_params: bool = False
    is_cross_origin: bool = False


# Negative keywords for telemetry, analytics, and static configurations
TELEMETRY_KEYWORDS = {
    "analytics", "telemetry", "tracking", "metric", "metrics", "log", "logger",
    "logging", "sentry", "datadog", "google-analytics", "doubleclick",
    "hotjar", "mixpanel", "segment", "clarity",
}

CONFIG_KEYWORDS = {
    "config", "settings", "options", "preferences", "i18n", "locales",
    "translation", "translations", "theme", "auth", "session", "token",
    "tokens", "featureflags", "flags", "env", "manifest",
    "cities", "city", "states", "state", "countries", "country",
    "provinces", "province", "districts", "district", "postal",
    "pincode", "zipcode", "zipcodes", "locations", "geo",
    "currencies", "currency", "languages", "language", "timezones",
}

EXHIBITOR_PATH_TOKENS = {
    "exhibitor", "exhibitors", "company", "companies", "vendor", "vendors",
    "participant", "participants", "stand", "stands", "booth", "booths",
    "directory", "catalog", "catalogue", "listhandler", "exhibitorlist",
}

PAGINATION_QUERY_TOKENS = {
    "page", "pageno", "pageindex", "currentpage", "offset", "start",
    "skip", "limit", "size", "pagesize", "count", "cursor", "token",
}


def get_canonical_origin(url: str) -> tuple[str, str, int]:
    """
    Computes normalized (normalized_scheme, normalized_hostname, effective_port) tuple.
    Rules:
    - scheme: lowercased ("http" or "https")
    - hostname: lowercased, stripped of trailing dots
    - effective_port: explicit port or default (443 for https, 80 for http)
    - HTTP and HTTPS are distinct origins.
    - Default vs explicit equivalent ports are identical origins.
    """
    if not url or not isinstance(url, str):
        raise InvalidURLError("URL must be a non-empty string.")

    parsed = urlsplit(url.strip())
    scheme = (parsed.scheme or "http").lower()
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise InvalidURLError(f"Invalid URL missing hostname: {url}")

    default_port = 443 if scheme == "https" else 80
    effective_port = parsed.port or default_port

    return (scheme, hostname, effective_port)


def is_same_origin(url_a: str, url_b: str) -> bool:
    """Check if two URLs share the exact same canonical origin."""
    try:
        return get_canonical_origin(url_a) == get_canonical_origin(url_b)
    except Exception:
        return False


def sanitize_request_headers_for_target(
    target_url: str,
    base_url: str,
    candidate_headers: Optional[dict[str, str]] = None,
    explicit_origin_auth: Optional[dict[str, dict[str, str]]] = None,
) -> dict[str, str]:
    """
    Enforces the Origin-Trust Policy:
    Never forwards ambient cookies, authorization tokens, or API keys to cross-origin targets.
    Credentials are attached ONLY when target_url's exact canonical origin matches base_url,
    or when explicit_origin_auth explicitly authorizes target_url's canonical origin.
    """
    safe_headers = {
        "User-Agent": "Mozilla/5.0 (compatible; UniversalExhibitorAgent/1.0)",
        "Accept": "application/json, text/plain, */*",
    }

    if not candidate_headers:
        return safe_headers

    target_origin = get_canonical_origin(target_url)
    base_origin = get_canonical_origin(base_url)

    # Check if target is same origin as base
    if target_origin == base_origin:
        # Same-origin request: attach candidate headers
        safe_headers.update(candidate_headers)
        return safe_headers

    # Check explicit origin authorization
    if explicit_origin_auth:
        origin_str = f"{target_origin[0]}://{target_origin[1]}:{target_origin[2]}"
        if origin_str in explicit_origin_auth:
            safe_headers.update(explicit_origin_auth[origin_str])
            return safe_headers

    # Cross-origin: strip all sensitive headers
    sensitive_keys = {
        "authorization", "cookie", "proxy-authorization", "apikey",
        "x-api-key", "token", "x-auth-token", "x-csrf-token", "x-xsrf-token",
    }
    for k, v in candidate_headers.items():
        if k.lower() not in sensitive_keys:
            safe_headers[k] = v

    return safe_headers


class APISurfaceScanner:
    """
    Inspects HTML and scripts for observable candidate endpoints.
    Scores candidates using affirmative evidence and applies negative filters
    to prevent blind requests and telemetry polling.
    """

    def __init__(self, base_url: str):
        self.base_url = base_url
        self.base_origin = get_canonical_origin(base_url)

    def scan(self, html: str) -> list[EndpointCandidate]:
        """Scan HTML and script contents, score candidates, and return top ranked candidates."""
        if not html or not isinstance(html, str):
            return []

        raw_candidates: dict[str, tuple[EndpointEvidenceSource, list[str]]] = {}

        # 1. Inspect HTML data attributes: data-api, data-endpoint, data-source, data-url
        data_attr_regex = re.compile(
            r"""data-(?:api|endpoint|source|exhibitors-url|fetch-url)\s*=\s*['"]([^'"]+)['"]""",
            re.IGNORECASE,
        )
        for m in data_attr_regex.finditer(html):
            raw_url = m.group(1).strip()
            if raw_url and not raw_url.startswith("#"):
                raw_candidates.setdefault(raw_url, (EndpointEvidenceSource.DATA_ATTRIBUTE, []))[1].append("data-attribute")

        # 2. Inspect script fetch / $.ajax / axios patterns
        fetch_regex = re.compile(
            r"""(?:fetch|axios(?:\.get)?|\$\.ajax|\$\.getJSON)\s*\(\s*['"]([^'"]+)['"]""",
            re.IGNORECASE,
        )
        for m in fetch_regex.finditer(html):
            raw_url = m.group(1).strip()
            if raw_url:
                raw_candidates.setdefault(raw_url, (EndpointEvidenceSource.INLINE_FETCH_SCRIPT, []))[1].append("script-fetch")

        # 3. Inspect inline script AJAX config objects: url: '/api/...'
        ajax_config_regex = re.compile(
            r"""url\s*:\s*['"]([^'"]*(?:api|handler|json|ashx|graphql)[^'"]*)['"]""",
            re.IGNORECASE,
        )
        for m in ajax_config_regex.finditer(html):
            raw_url = m.group(1).strip()
            if raw_url:
                raw_candidates.setdefault(raw_url, (EndpointEvidenceSource.AJAX_CONFIG_OBJECT, []))[1].append("ajax-config")

        # 4. General API URL pattern heuristics in script bodies
        general_url_regex = re.compile(
            r"""['"]((?:https?://[^'"]+)?/(?:api|v\d+|wp-json|handlers?|customapi)/[^'"\s<>]+)['"]""",
            re.IGNORECASE,
        )
        for m in general_url_regex.finditer(html):
            raw_url = m.group(1).strip()
            if raw_url and raw_url not in raw_candidates:
                raw_candidates[raw_url] = (EndpointEvidenceSource.HEURISTIC_URL_STRING, ["heuristic-url"])

        # Score and normalize each candidate
        scored_candidates: list[EndpointCandidate] = []
        for raw_url, (source, tokens) in raw_candidates.items():
            candidate = self._evaluate_and_score_candidate(raw_url, source, tokens)
            if candidate and candidate.score >= 40.0:
                scored_candidates.append(candidate)

        # Sort by score descending
        scored_candidates.sort(key=lambda c: c.score, reverse=True)
        return scored_candidates

    def _evaluate_and_score_candidate(
        self,
        raw_url: str,
        source: EndpointEvidenceSource,
        tokens: list[str],
    ) -> Optional[EndpointCandidate]:
        """Evaluate, validate, and compute evidence score for candidate URL."""
        try:
            full_url = urljoin(self.base_url, raw_url)
            parsed = urlparse(full_url)
        except Exception:
            return None

        # Must be http or https
        if parsed.scheme.lower() not in {"http", "https"}:
            return None

        path_lower = (parsed.path or "").lower()
        query_lower = (parsed.query or "").lower()
        full_lower = full_url.lower()

        # Reject static assets
        if any(path_lower.endswith(ext) for ext in [
            ".css", ".js", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".ico", ".woff", ".woff2", ".ttf",
        ]):
            return None

        # Check negative keywords
        path_segments = set(re.split(r"[/._\-?=&]+", path_lower + " " + query_lower))
        if any(kw in path_segments for kw in TELEMETRY_KEYWORDS):
            return None
        if any(kw in path_segments for kw in CONFIG_KEYWORDS):
            return None

        # Evidence scoring
        score = 0.0

        if source == EndpointEvidenceSource.DATA_ATTRIBUTE:
            score += 40.0
        elif source in {EndpointEvidenceSource.INLINE_FETCH_SCRIPT, EndpointEvidenceSource.AJAX_CONFIG_OBJECT}:
            score += 35.0
        elif source == EndpointEvidenceSource.EMBEDDED_JSON_KEY:
            score += 30.0
        else:
            score += 15.0

        # Exhibitor path tokens
        if any(tok in path_lower for tok in EXHIBITOR_PATH_TOKENS):
            score += 30.0
            tokens.append("exhibitor-token")

        # Pagination query parameters
        parsed_query = parse_qs(parsed.query, keep_blank_values=True)
        has_pagination = any(k.lower() in PAGINATION_QUERY_TOKENS for k in parsed_query)
        if has_pagination:
            score += 20.0
            tokens.append("pagination-param")

        # JSON extension or REST endpoint pattern
        if any(p in path_lower for p in [".json", ".ashx", ".axd", "/api/", "/wp-json/"]):
            score += 15.0

        # Origin evaluation
        is_cross = not is_same_origin(full_url, self.base_url)
        if is_cross:
            score -= 50.0  # Penalty for untrusted cross-origin
        else:
            score += 10.0  # Same-origin bonus

        return EndpointCandidate(
            url=full_url,
            score=score,
            source=source,
            evidence_tokens=tokens,
            has_pagination_params=has_pagination,
            is_cross_origin=is_cross,
        )
