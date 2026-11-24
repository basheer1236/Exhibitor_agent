"""
Backend configuration and enumerations for HTML record extraction.

Supports:
- LEGACY: Existing BeautifulSoup extraction.
- SCRAPLING: In-memory Scrapling adapter with quality evaluation and fallback.
- HYBRID: Multi-engine extraction reconciled via ReconciliationEngine.

Default backend is strictly LEGACY.
"""

from enum import Enum
import logging
import os
from typing import Optional
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ScraperHTMLBackend(str, Enum):
    """
    Supported HTML extraction backend identifiers.
    """
    LEGACY = "legacy"
    SCRAPLING = "scrapling"
    HYBRID = "hybrid"


class BackendConfig(BaseModel):
    """
    Configuration container for HTML extraction backend selection.
    """
    backend: ScraperHTMLBackend = Field(
        default=ScraperHTMLBackend.LEGACY,
        description="Active HTML extraction backend",
    )

    @classmethod
    def from_env(cls, strict: bool = False) -> "BackendConfig":
        """
        Construct BackendConfig from the SCRAPER_HTML_BACKEND environment variable.
        Resolves case-insensitively with alias support (e.g. 'bs4', 'beautifulsoup' -> LEGACY).
        When strict=True, invalid strings raise ValueError; otherwise, logs a warning
        and defaults safely to LEGACY.
        """
        raw_val = os.getenv("SCRAPER_HTML_BACKEND", "legacy")
        cleaned = (raw_val or "legacy").strip().lower()

        # Legacy aliases
        if cleaned in ("legacy", "bs4", "beautifulsoup", ""):
            return cls(backend=ScraperHTMLBackend.LEGACY)
        elif cleaned == "scrapling":
            return cls(backend=ScraperHTMLBackend.SCRAPLING)
        elif cleaned == "hybrid":
            return cls(backend=ScraperHTMLBackend.HYBRID)
        else:
            msg = (
                f"Unknown or unsupported SCRAPER_HTML_BACKEND: '{raw_val}'. "
                "Allowed options are 'legacy', 'scrapling', or 'hybrid'."
            )
            if strict:
                raise ValueError(msg)
            logger.warning("%s Defaulting deterministically to 'legacy'.", msg)
            return cls(backend=ScraperHTMLBackend.LEGACY)
