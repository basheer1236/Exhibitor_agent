"""
Legacy BeautifulSoup HTML extractor adapter.

Delegates directly to the internal BeautifulSoup extraction implementation (_extract_html_records_internal)
preserving all legacy parsing heuristics, normalization, and validation without recursive routing.
"""

from typing import List

from app.models.exhibitor import ExhibitorRecord
from app.extraction.adapters.base import BaseHTMLExtractorAdapter


class LegacyBS4ExtractorAdapter(BaseHTMLExtractorAdapter):
    """
    Adapter encapsulating the legacy BeautifulSoup4 extraction engine.
    """

    @property
    def backend_name(self) -> str:
        return "legacy"

    def extract(self, html: str, source_url: str) -> List[ExhibitorRecord]:
        """
        Extract exhibitor records using the internal BeautifulSoup pipeline.
        Non-recursive: delegates directly to _extract_html_records_internal.
        """
        from app.extraction.html_records import _extract_html_records_internal

        return _extract_html_records_internal(html=html, source_url=source_url)
