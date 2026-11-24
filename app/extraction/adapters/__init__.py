"""
HTML Extractor Adapters module.
"""

from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
from app.extraction.adapters.scrapling_adapter import ScraplingExtractorAdapter
from app.extraction.adapters.hybrid_adapter import HybridExtractorAdapter
from app.extraction.adapters.factory import HTMLExtractorFactory
from app.extraction.adapters.process_worker import ParserWorkerPool
from app.extraction.adapters.models import (
    WorkerMessage,
    WorkerRecordDict,
    ExtractionResult,
    ExtractionComparison,
)
from app.extraction.adapters.quality import (
    evaluate_scrapling_quality,
    ScraplingQualityResult,
    has_meaningful_exhibitor_content,
)

__all__ = [
    "BaseHTMLExtractorAdapter",
    "LegacyBS4ExtractorAdapter",
    "ScraplingExtractorAdapter",
    "HybridExtractorAdapter",
    "HTMLExtractorFactory",
    "ParserWorkerPool",
    "WorkerMessage",
    "WorkerRecordDict",
    "ExtractionResult",
    "ExtractionComparison",
    "evaluate_scrapling_quality",
    "ScraplingQualityResult",
    "has_meaningful_exhibitor_content",
]
