"""
Extraction package initialization.
Exports adaptive API pagination, API mapping, and multi-source reconciliation.
"""

from app.extraction.api_pagination_adaptive import (
    AdaptiveAPIPaginator,
    AdaptivePaginationResult,
    PaginationStatus,
    PaginationStyle,
)
from app.extraction.api_mapper import APIRecordMapper
from app.extraction.reconciliation import (
    ExhibitorIdentityKey,
    ReconciliationEngine,
    ReconciledRecord,
    compute_event_namespace,
    extract_identity_key,
)

__all__ = [
    "AdaptiveAPIPaginator",
    "AdaptivePaginationResult",
    "PaginationStatus",
    "PaginationStyle",
    "APIRecordMapper",
    "ExhibitorIdentityKey",
    "ReconciliationEngine",
    "ReconciledRecord",
    "compute_event_namespace",
    "extract_identity_key",
]
