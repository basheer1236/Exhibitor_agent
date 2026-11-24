"""
Hybrid extraction adapter reconciling legacy BeautifulSoup and Scrapling extraction.

Executes both extraction engines against the same pre-fetched HTML,
reconciles the record streams using the established ReconciliationEngine,
and records differential metrics in ExtractionComparison.
"""

import logging
import time
from typing import Any, Dict, List, Optional, Set

from app.core.contracts import (
    AdaptiveExhibitorRecord,
    EvidenceTier,
    FieldProvenance,
)
from app.extraction.adapters.base import BaseHTMLExtractorAdapter
from app.extraction.adapters.models import ExtractionComparison
from app.extraction.deduplicator import deduplicate_with_stats
from app.extraction.reconciliation import ReconciliationEngine
from app.models.exhibitor import ExhibitorRecord

logger = logging.getLogger(__name__)


def _to_adaptive(
    rec: ExhibitorRecord,
    source_url: str,
    method: str = "DOM_CARD",
) -> AdaptiveExhibitorRecord:
    """
    Wrap an ExhibitorRecord into AdaptiveExhibitorRecord with explicit Tier 3 provenance.
    """
    tier = EvidenceTier.TIER_3_CONTAINER_DOM

    def _prov(val: Optional[Any]) -> Optional[FieldProvenance]:
        if val is None or str(val).strip() == "":
            return None
        return FieldProvenance(
            value=val,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method=method,
            raw_snippet=str(val)[:150],
        )

    return AdaptiveExhibitorRecord(
        exhibitor_id=rec.exhibitor_id,
        company_name=FieldProvenance(
            value=rec.company_name,
            evidence_tier=tier,
            source_url=source_url,
            extraction_method=method,
            raw_snippet=str(rec.company_name)[:150],
        ),
        description=_prov(rec.description),
        website=_prov(rec.website),
        email=_prov(rec.email),
        emails=list(rec.emails),
        phone=_prov(rec.phone),
        phones=list(rec.phones),
        address=_prov(rec.address),
        country=_prov(rec.country),
        city=_prov(rec.city),
        state=_prov(rec.state),
        booth=_prov(rec.booth),
        hall=_prov(rec.hall),
        category=list(rec.category),
        products=list(rec.products),
        detail_url=rec.detail_url,
        source_url=rec.source_url or source_url,
    )


class HybridExtractorAdapter(BaseHTMLExtractorAdapter):
    """
    Adapter orchestrating multi-engine extraction and evidence-based reconciliation.
    """

    def __init__(
        self,
        legacy_adapter: Optional[BaseHTMLExtractorAdapter] = None,
        scrapling_adapter: Optional[BaseHTMLExtractorAdapter] = None,
        reconciliation_engine: Optional[ReconciliationEngine] = None,
    ) -> None:
        from app.extraction.adapters.legacy_bs4 import LegacyBS4ExtractorAdapter
        from app.extraction.adapters.scrapling_adapter import ScraplingExtractorAdapter

        self.legacy_adapter = legacy_adapter or LegacyBS4ExtractorAdapter()
        self.scrapling_adapter = scrapling_adapter or ScraplingExtractorAdapter()
        self.reconciliation_engine = reconciliation_engine or ReconciliationEngine()
        self.last_comparison: Optional[ExtractionComparison] = None
        self.last_telemetry: Optional[Dict[str, Any]] = None

    @property
    def backend_name(self) -> str:
        return "hybrid"

    def extract(self, html: str, source_url: str) -> List[ExhibitorRecord]:
        """
        Execute both extraction backends and reconcile via ReconciliationEngine.
        """
        start_total = time.perf_counter()
        errors: List[str] = []

        if not html or not html.strip():
            comparison = ExtractionComparison(
                reconciliation_outcome="EMPTY",
                total_duration_ms=(time.perf_counter() - start_total) * 1000.0,
            )
            self.last_comparison = comparison
            self.last_telemetry = {
                "requested_backend": "hybrid",
                "effective_backend": "hybrid",
                "fallback_triggered": False,
                "fallback_reason": None,
                "comparison": comparison.model_dump(),
                "total_duration_ms": comparison.total_duration_ms,
            }
            return []

        # 1. Execute Legacy Extraction
        start_leg = time.perf_counter()
        legacy_records: List[ExhibitorRecord] = []
        try:
            legacy_records = self.legacy_adapter.extract(html, source_url)
        except Exception as e:
            err_msg = f"Legacy extraction error: {e}"
            logger.error(err_msg)
            errors.append(err_msg)
        leg_duration = (time.perf_counter() - start_leg) * 1000.0

        # 2. Execute Scrapling Extraction
        start_scr = time.perf_counter()
        scrapling_records: List[ExhibitorRecord] = []
        try:
            scrapling_records = self.scrapling_adapter.extract(html, source_url)
        except Exception as e:
            err_msg = f"Scrapling extraction error: {e}"
            logger.error(err_msg)
            errors.append(err_msg)
        scr_duration = (time.perf_counter() - start_scr) * 1000.0

        # 3. Convert to AdaptiveExhibitorRecord with provenance
        legacy_adaptive = [_to_adaptive(r, source_url, "DOM_CARD") for r in legacy_records]
        scrapling_adaptive = [_to_adaptive(r, source_url, "SCRAPLING_DOM") for r in scrapling_records]

        # 4. Reconcile records via ReconciliationEngine
        start_rec = time.perf_counter()
        reconciled_groups = self.reconciliation_engine.reconcile_sources(
            primary_records=scrapling_adaptive,
            secondary_records=legacy_adaptive,
        )

        # 4b. Compatibility Path: Merge unresolved single-page records sharing identical
        # normalized company name without location (booth/hall) or ID conflicts.
        from app.extraction.reconciliation import extract_identity_key
        merged_groups: List[Any] = []
        for grp in reconciled_groups:
            c_key = extract_identity_key(grp.record)
            merged = False
            for target in merged_groups:
                t_key = extract_identity_key(target.record)
                if (
                    c_key.event_namespace.lower() == t_key.event_namespace.lower()
                    and c_key.normalized_name
                    and c_key.normalized_name == t_key.normalized_name
                ):
                    # Check for conflicting booth, hall, or exhibitor_id (substrings / sub-components are not conflicts)
                    b_c = c_key.booth.lower().strip() if c_key.booth else ""
                    b_t = t_key.booth.lower().strip() if t_key.booth else ""
                    booth_conflict = bool(b_c and b_t and b_c != b_t and b_c not in b_t and b_t not in b_c)

                    h_c = c_key.hall.lower().strip() if c_key.hall else ""
                    h_t = t_key.hall.lower().strip() if t_key.hall else ""
                    hall_conflict = bool(h_c and h_t and h_c != h_t and h_c not in h_t and h_t not in h_c)

                    id_conflict = bool(c_key.exhibitor_id and t_key.exhibitor_id and c_key.exhibitor_id.lower().strip() != t_key.exhibitor_id.lower().strip())

                    if not booth_conflict and not hall_conflict and not id_conflict:
                        self.reconciliation_engine._merge_into_group(target, grp.record)
                        merged = True
                        break
            if not merged:
                merged_groups.append(grp)

        reconciled_groups = merged_groups
        rec_duration = (time.perf_counter() - start_rec) * 1000.0

        # 5. Convert reconciled groups to ExhibitorRecord
        unfiltered_reconciled = [group.to_legacy_record() for group in reconciled_groups]

        # 6. Deduplicate to eliminate any duplicate emissions
        reconciled_records, dups_removed = deduplicate_with_stats(unfiltered_reconciled)

        # 7. Compute differential comparison statistics
        leg_names: Set[str] = {r.company_name.strip().lower() for r in legacy_records if r.company_name}
        scr_names: Set[str] = {r.company_name.strip().lower() for r in scrapling_records if r.company_name}

        matched_names = leg_names & scr_names
        legacy_only_names = leg_names - scr_names
        scrapling_only_names = scr_names - leg_names

        conflicts_count = sum(len(g.field_conflicts) for g in reconciled_groups)

        # Determine reconciliation outcome
        if len(reconciled_records) == 0:
            outcome = "EMPTY"
        elif conflicts_count > 0:
            outcome = "CONFLICTS_RESOLVED"
        elif len(scrapling_only_names) > 0 and len(legacy_only_names) == 0:
            outcome = "SCRAPLING_SUPERIOR"
        elif len(legacy_only_names) > 0 and len(scrapling_only_names) == 0:
            outcome = "LEGACY_SUPERIOR"
        elif len(matched_names) > 0 and len(scrapling_only_names) == 0 and len(legacy_only_names) == 0:
            outcome = "MATCHED"
        else:
            outcome = "MERGED"

        total_duration = (time.perf_counter() - start_total) * 1000.0

        comparison = ExtractionComparison(
            legacy_count=len(legacy_records),
            scrapling_count=len(scrapling_records),
            reconciled_count=len(reconciled_records),
            legacy_only_count=len(legacy_only_names),
            scrapling_only_count=len(scrapling_only_names),
            matched_count=len(matched_names),
            duplicate_count=dups_removed,
            field_differences_count=len(matched_names) if len(matched_names) > 0 else 0,
            conflicts_detected=conflicts_count,
            reconciliation_outcome=outcome,
            legacy_duration_ms=leg_duration,
            scrapling_duration_ms=scr_duration,
            reconciliation_duration_ms=rec_duration,
            total_duration_ms=total_duration,
            errors=errors,
        )

        self.last_comparison = comparison
        self.last_telemetry = {
            "requested_backend": "hybrid",
            "effective_backend": "hybrid" if len(reconciled_records) > 0 else ("legacy" if len(legacy_records) > 0 else "hybrid"),
            "fallback_triggered": False,
            "fallback_reason": None,
            "comparison": comparison.model_dump(),
            "total_duration_ms": total_duration,
        }

        return reconciled_records
