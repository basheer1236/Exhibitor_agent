"""
DOM extraction subpackage.
Provides deterministic, structural card-to-link association and boundary detection.
"""

from app.extraction.dom.container_matcher import (
    ContainerMatcher,
    DOMCardAssociation,
    LinkCategory,
    WebsiteEvidence,
    WebsiteState,
)

__all__ = [
    "ContainerMatcher",
    "DOMCardAssociation",
    "LinkCategory",
    "WebsiteEvidence",
    "WebsiteState",
]
