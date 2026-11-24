"""
Factory for constructing HTML extractor adapters based on BackendConfig.

Supports LEGACY, SCRAPLING, and HYBRID backends without duplicate worker pools
or circular dependencies.
"""

import logging
from typing import Optional

from app.config.backend import BackendConfig, ScraperHTMLBackend
from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.process_worker import ParserWorkerPool

logger = logging.getLogger(__name__)


class HTMLExtractorFactory:
    """
    Factory creating configured BaseHTMLExtractorAdapter instances.
    Maintains a shared ParserWorkerPool instance for process-isolated backends.
    """
    _shared_worker_pool: Optional[ParserWorkerPool] = None

    @classmethod
    def get_shared_worker_pool(cls) -> ParserWorkerPool:
        """Get or initialize the shared ParserWorkerPool singleton."""
        if cls._shared_worker_pool is None:
            cls._shared_worker_pool = ParserWorkerPool()
        return cls._shared_worker_pool

    @classmethod
    def reset_shared_worker_pool(cls) -> None:
        """Reset the shared worker pool reference (useful in testing)."""
        cls._shared_worker_pool = None

    @classmethod
    def create(cls, config: Optional[BackendConfig] = None) -> BaseHTMLExtractorAdapter:
        """
        Construct the appropriate extractor adapter based on BackendConfig.
        Defaults deterministically to LegacyBS4ExtractorAdapter.
        """
        if config is None:
            config = BackendConfig.from_env()

        if config.backend == ScraperHTMLBackend.LEGACY:
            from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
            return LegacyBS4ExtractorAdapter()

        elif config.backend == ScraperHTMLBackend.SCRAPLING:
            from app.extraction.adapters.scrapling_adapter import ScraplingExtractorAdapter
            pool = cls.get_shared_worker_pool()
            return ScraplingExtractorAdapter(worker_pool=pool)

        elif config.backend == ScraperHTMLBackend.HYBRID:
            from app.extraction.adapters.hybrid_adapter import HybridExtractorAdapter
            from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
            from app.extraction.adapters.scrapling_adapter import ScraplingExtractorAdapter

            pool = cls.get_shared_worker_pool()
            legacy = LegacyBS4ExtractorAdapter()
            scrapling = ScraplingExtractorAdapter(worker_pool=pool)
            return HybridExtractorAdapter(
                legacy_adapter=legacy,
                scrapling_adapter=scrapling,
            )

        else:
            logger.warning(
                "Unrecognized backend '%s'; defaulting to Legacy BS4 adapter.",
                config.backend,
            )
            from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
            return LegacyBS4ExtractorAdapter()
