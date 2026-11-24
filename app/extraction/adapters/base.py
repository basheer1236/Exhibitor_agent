"""
Abstract base class for HTML extractor adapters.

Provides a unified interface for extracting ExhibitorRecord objects from HTML documents,
supporting both legacy BeautifulSoup and modern Scrapling backends.
"""

from abc import ABC, abstractmethod
from typing import List

from app.models.exhibitor import ExhibitorRecord


class BaseHTMLExtractorAdapter(ABC):
    """
    Contract for HTML extractor adapters.
    """

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """
        Identifier for this extraction backend (e.g. 'legacy', 'scrapling').
        """
        pass

    @abstractmethod
    def extract(self, html: str, source_url: str) -> List[ExhibitorRecord]:
        """
        Extract exhibitor records from the provided HTML string.

        Args:
            html: Raw HTML string of the target page.
            source_url: Canonical source URL of the page being scraped.

        Returns:
            List of normalized ExhibitorRecord instances.
        """
        pass
