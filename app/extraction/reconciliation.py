"""
Multi-source reconciliation engine and compound identity de-duplicator.
Merges records across DOM and API layers using namespace-aware compound keys,
enforces strict evidence-tier precedence and deterministic intra-tier source authority,
and preserves all competing same-tier values in ReconciledRecord without modifying M1 contracts.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional
from urllib.parse import urlparse

from app.core.contracts import (
    AdaptiveExhibitorRecord,
    EvidenceTier,
    FieldProvenance,
)
from app.extraction.normalizer import normalize_company_name


@dataclass(frozen=True)
class ExhibitorIdentityKey:
    """
    Namespace-aware compound identity key preventing cross-event collisions
    and resolving duplicate-name stand ambiguities.
    """
    event_namespace: str                # e.g. "imtex2026.com"
    normalized_name: str                # e.g. "apex industrial tools"
    booth: Optional[str] = None         # e.g. "B-101"
    hall: Optional[str] = None          # e.g. "Hall 2"
    exhibitor_id: Optional[str] = None  # e.g. "EXH-9942"

    def match_decision(self, other: "ExhibitorIdentityKey") -> str:
        """
        Evaluate match outcome against another identity key.
        Returns: "MERGE", "DISTINCT", "CONFLICT", or "UNRESOLVED".
        """
        # Rule 1: Different event namespaces never merge
        if self.event_namespace.lower() != other.event_namespace.lower():
            return "DISTINCT"

        same_id = bool(
            self.exhibitor_id and other.exhibitor_id and
            self.exhibitor_id.strip().lower() == other.exhibitor_id.strip().lower()
        )

        norm_name_a = self.normalized_name.strip().lower()
        norm_name_b = other.normalized_name.strip().lower()

        names_consistent = bool(
            norm_name_a and norm_name_b and
            (norm_name_a == norm_name_b or norm_name_a in norm_name_b or norm_name_b in norm_name_a)
        )

        # Rule 2: Same ID + Conflicting Name -> Identity Conflict (do not merge!)
        if same_id and not names_consistent:
            return "CONFLICT"

        # Rule 3: Same ID + Consistent Name -> Strong Match
        if same_id and names_consistent:
            return "MERGE"

        # Compare physical booth / hall locations
        clean_booth_a = self.booth.strip().lower() if self.booth else ""
        clean_booth_b = other.booth.strip().lower() if other.booth else ""

        clean_hall_a = self.hall.strip().lower() if self.hall else ""
        clean_hall_b = other.hall.strip().lower() if other.hall else ""

        has_booth_both = bool(clean_booth_a and clean_booth_b)
        has_hall_both = bool(clean_hall_a and clean_hall_b)

        booths_match = has_booth_both and (clean_booth_a == clean_booth_b)
        booths_conflict = has_booth_both and (clean_booth_a != clean_booth_b)

        halls_match = has_hall_both and (clean_hall_a == clean_hall_b)
        halls_conflict = has_hall_both and (clean_hall_a != clean_hall_b)

        # Rule 4: Consistent Name + Conflicting Booth/Hall -> Distinct Entities (do not merge!)
        if names_consistent and (booths_conflict or halls_conflict):
            return "DISTINCT"

        # Rule 5: Consistent Name + Matching Booth or Hall -> Strong Match
        if names_consistent and (booths_match or (halls_match and not booths_conflict)):
            return "MERGE"

        # Rule 6: Consistent Name + Missing Booth/Hall on either/both -> Unresolved (do not merge name-only!)
        if names_consistent and (not has_booth_both and not has_hall_both):
            return "UNRESOLVED"

        # Rule 7: Different names -> Distinct
        return "DISTINCT"


@dataclass
class ReconciledRecord:
    """
    Forensic audit wrapper for reconciled adaptive records.
    Retains all competing same-tier FieldProvenance values without schema drift.
    """
    record: AdaptiveExhibitorRecord
    field_conflicts: dict[str, list[FieldProvenance]] = field(default_factory=dict)
    is_unresolved: bool = False
    unresolved_fields: set[str] = field(default_factory=set)

    def to_legacy_record(self):
        """Pass-through to underlying record; emits None for unresolved scalar conflicts."""
        return self.record.to_legacy_record()


# Numeric ranking for evidence tiers: Tier 1 > Tier 2 > Tier 3 > Tier 4 > Tier 0
TIER_RANK: dict[EvidenceTier, int] = {
    EvidenceTier.TIER_1_VERIFIED_API: 4,
    EvidenceTier.TIER_2_STRUCTURED_SCHEMA: 3,
    EvidenceTier.TIER_3_CONTAINER_DOM: 2,
    EvidenceTier.TIER_4_HEURISTIC_REGEX: 1,
    EvidenceTier.TIER_0_UNAVAILABLE: 0,
}

# Intra-tier source authority rankings (applies ONLY within the exact same tier)
INTRA_TIER_AUTHORITY: dict[str, int] = {
    # Tier 1
    "API_DETAIL": 30,
    "API_PAYLOAD": 20,
    "API_COLLECTION": 20,
    # Tier 2
    "JSON_LD": 25,
    "MICRODATA": 20,
    # Tier 3
    "LCA_CONTAINER_MATCH": 15,
    "DOM_CARD": 15,
    "DOM_TABLE_ROW": 12,
    "DOM_LIST_ITEM": 10,
    # Tier 4
    "ONCLICK_HANDLER": 8,
    "SCRIPT_DATASET_REGEX": 6,
    "UNANCHORED_BODY_REGEX": 4,
}


def compute_event_namespace(url: str) -> str:
    """Derive event namespace slug from source URL netloc."""
    try:
        parsed = urlparse(url)
        return (parsed.netloc or "unknown_event").lower().strip(".")
    except Exception:
        return "unknown_event"


def extract_identity_key(rec: AdaptiveExhibitorRecord) -> ExhibitorIdentityKey:
    """Construct an ExhibitorIdentityKey from an AdaptiveExhibitorRecord."""
    name_str = str(rec.company_name.value or "").strip()
    norm_name = normalize_company_name(name_str)

    booth_str = str(rec.booth.value).strip() if rec.booth and rec.booth.value else None
    hall_str = str(rec.hall.value).strip() if rec.hall and rec.hall.value else None

    namespace = compute_event_namespace(rec.source_url)
    return ExhibitorIdentityKey(
        event_namespace=namespace,
        normalized_name=norm_name,
        booth=booth_str,
        hall=hall_str,
        exhibitor_id=rec.exhibitor_id,
    )


class ReconciliationEngine:
    """
    Deterministic multi-source merger.
    Reconciles API and DOM records using compound keys, strictly prioritizes
    higher evidence tiers, and records equal-authority conflicts in ReconciledRecord.
    """

    def reconcile_sources(
        self,
        primary_records: list[AdaptiveExhibitorRecord],
        secondary_records: list[AdaptiveExhibitorRecord],
    ) -> list[ReconciledRecord]:
        """
        Merge primary and secondary record sets.
        Operation is deterministic and commutative across identical tiers.
        """
        all_inputs = list(primary_records) + list(secondary_records)
        reconciled_groups: list[ReconciledRecord] = []

        for candidate in all_inputs:
            c_key = extract_identity_key(candidate)
            matched_group = None

            for group in reconciled_groups:
                g_key = extract_identity_key(group.record)
                decision = c_key.match_decision(g_key)
                if decision == "MERGE":
                    matched_group = group
                    break

            if matched_group:
                # Merge candidate into existing group
                self._merge_into_group(matched_group, candidate)
            else:
                # If primary dataset is an established verified collection (e.g. >= 20 Tier 1 records),
                # secondary candidates must have affirmative exhibitor evidence (booth or hall) to be admitted as new entities
                is_from_secondary = candidate in secondary_records and candidate not in primary_records
                has_large_verified_primary = len(primary_records) >= 20 and any(
                    r.company_name.evidence_tier == EvidenceTier.TIER_1_VERIFIED_API for r in primary_records[:10]
                )
                if is_from_secondary and has_large_verified_primary:
                    has_booth = bool(candidate.booth and candidate.booth.value)
                    has_hall = bool(candidate.hall and candidate.hall.value)
                    if not has_booth and not has_hall:
                        # Reject loose website navigation/footer link that leaked into secondary records
                        continue

                # Create a new reconciled group
                reconciled_groups.append(ReconciledRecord(record=candidate))

        return reconciled_groups

    def _merge_into_group(
        self,
        group: ReconciledRecord,
        incoming: AdaptiveExhibitorRecord,
    ) -> None:
        """Merge incoming record fields into group.record adhering to tier and authority rules."""
        base = group.record

        # 1. Exhibitor ID
        if not base.exhibitor_id and incoming.exhibitor_id:
            base.exhibitor_id = incoming.exhibitor_id

        # 2. Detail URL (Never overwrite an existing valid detail URL with None/empty)
        if not base.detail_url and incoming.detail_url:
            base.detail_url = incoming.detail_url

        # 3. Scalar fields with provenance
        scalar_fields = [
            "description", "website", "email", "phone",
            "address", "city", "state", "country", "booth", "hall",
        ]
        for f_name in scalar_fields:
            base_prov = getattr(base, f_name)
            inc_prov = getattr(incoming, f_name)
            merged_prov, conflict_list = self._reconcile_field_provenance(base_prov, inc_prov, f_name)
            setattr(base, f_name, merged_prov)

            if conflict_list:
                group.field_conflicts.setdefault(f_name, []).extend(conflict_list)
                if merged_prov and merged_prov.value is None and merged_prov.extraction_method == "UNRESOLVED_CONFLICT":
                    group.unresolved_fields.add(f_name)
                    group.is_unresolved = True

        # 4. Multi-value list fields: merge without data loss
        for em in incoming.emails:
            if em not in base.emails:
                base.emails.append(em)
        for ph in incoming.phones:
            if ph not in base.phones:
                base.phones.append(ph)
        for cat in incoming.category:
            if cat not in base.category:
                base.category.append(cat)
        for prod in incoming.products:
            if prod not in base.products:
                base.products.append(prod)

    def _reconcile_field_provenance(
        self,
        prov_a: Optional[FieldProvenance],
        prov_b: Optional[FieldProvenance],
        field_name: str,
    ) -> tuple[Optional[FieldProvenance], list[FieldProvenance]]:
        """
        Reconcile two field provenances deterministically.
        Rules:
        - If one is missing or has None/empty value: the non-empty one strictly wins.
        - If both have identical normalized values: keep top tier provenance.
        - If values conflict and tiers differ: higher evidence tier strictly wins.
        - If values conflict and tiers are identical:
          - Apply intra-tier source authority ladder.
          - If authority is identical: produce an UNRESOLVED_CONFLICT provenance with value=None.
        """
        has_a = bool(prov_a and prov_a.value is not None and str(prov_a.value).strip())
        has_b = bool(prov_b and prov_b.value is not None and str(prov_b.value).strip())

        if has_a and not has_b:
            return prov_a, []
        if has_b and not has_a:
            return prov_b, []
        if not has_a and not has_b:
            return None, []

        val_a_str = str(prov_a.value).strip()
        val_b_str = str(prov_b.value).strip()

        # Identical values: pick higher tier
        if val_a_str.lower() == val_b_str.lower():
            tier_a_rank = TIER_RANK.get(prov_a.evidence_tier, 0)
            tier_b_rank = TIER_RANK.get(prov_b.evidence_tier, 0)
            winner = prov_a if tier_a_rank >= tier_b_rank else prov_b
            return winner, []

        # Conflicting values: compare evidence tiers
        tier_a_rank = TIER_RANK.get(prov_a.evidence_tier, 0)
        tier_b_rank = TIER_RANK.get(prov_b.evidence_tier, 0)

        if tier_a_rank > tier_b_rank:
            # Tier A strictly wins; record Tier B as competing conflict
            return prov_a, [prov_b]
        elif tier_b_rank > tier_a_rank:
            # Tier B strictly wins; record Tier A as competing conflict
            return prov_b, [prov_a]

        # Same evidence tier: apply deterministic intra-tier source authority
        auth_a = INTRA_TIER_AUTHORITY.get(prov_a.extraction_method, 10)
        auth_b = INTRA_TIER_AUTHORITY.get(prov_b.extraction_method, 10)

        if auth_a > auth_b:
            return prov_a, [prov_b]
        elif auth_b > auth_a:
            return prov_b, [prov_a]

        # Equal authority and same tier: produce UNRESOLVED_CONFLICT with value=None
        # Ensures to_legacy_record() cleanly emits None rather than an arbitrary scalar!
        conflict_prov = FieldProvenance(
            value=None,
            evidence_tier=EvidenceTier.TIER_0_UNAVAILABLE,
            source_url=prov_a.source_url or prov_b.source_url,
            extraction_method="UNRESOLVED_CONFLICT",
            raw_snippet=f"CONFLICT: '{val_a_str}' vs '{val_b_str}'",
        )
        return conflict_prov, [prov_a, prov_b]
