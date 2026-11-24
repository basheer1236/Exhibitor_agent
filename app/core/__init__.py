"""Core contracts and data structures for the Adaptive Universal Extraction Engine."""

from app.core.contracts import (
    EvidenceTier,
    FieldProvenance,
    AdaptiveExhibitorRecord,
    DisaggregatedMetrics,
)
from app.core.budget import (
    DualTrackBudget,
    StaticAssetBudget,
    DataRequestBudget,
)

__all__ = [
    "EvidenceTier",
    "FieldProvenance",
    "AdaptiveExhibitorRecord",
    "DisaggregatedMetrics",
    "DualTrackBudget",
    "StaticAssetBudget",
    "DataRequestBudget",
]
