"""
Milestone 4.2: Asset Accounting Manager.
Enforces static bundle asset limits (counts and progressive byte ceilings)
across concurrent downloading streams using the real M1 DualTrackBudget.
"""

from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Dict, Optional, Set, Tuple

from app.core.budget import DualTrackBudget

logger = logging.getLogger(__name__)


@dataclass
class AssetState:
    """State tracking for a single logical static asset (.js or .css)."""
    logical_asset_id: str
    initial_url: str
    resource_type: str  # "Script" or "Stylesheet"
    request_ids: Set[str] = field(default_factory=set)
    admitted_bytes: int = 0
    is_reserved: bool = True
    is_finalized: bool = False
    is_aborted: bool = False
    created_at: float = field(default_factory=time.time)


class M4AssetAccountingManager:
    """
    Thread-safe asset accounting manager coordinating with M1 DualTrackBudget.
    
    Guarantees:
    1. An asset delivered in 50 chunks counts as 1 asset, not 50.
    2. A redirect chain (e.g. vendor.js -> cdn.vendor.js) counts as 1 asset.
    3. Aggregate bytes across concurrent in-flight streams are checked against max_asset_bytes.
    4. Aborted/cancelled assets commit admitted partial bytes and release reservations cleanly.
    5. Duplicate registrations or finalizations are strictly rejected.
    """

    def __init__(
        self,
        budget: DualTrackBudget,
        max_concurrent_streams: int = 15,
        max_buffer_bytes: int = 20_000_000,
    ):
        self.budget = budget
        self.max_concurrent_streams = max_concurrent_streams
        self.max_buffer_bytes = max_buffer_bytes

        self._lock = threading.RLock()
        self._active_assets: Dict[str, AssetState] = {}
        self._request_to_asset_map: Dict[str, str] = {}
        self._reserved_count: int = 0
        self._total_active_buffer_bytes: int = 0

    # ----------------------------------------------------------------------
    # Reservation and Identity Tracking
    # ----------------------------------------------------------------------

    def reserve_asset(
        self,
        logical_asset_id: str,
        request_id: str,
        url: str,
        resource_type: str,
    ) -> bool:
        """
        Atomically reserves capacity for a logical static asset (Script or Stylesheet).
        If logical_asset_id was already reserved (e.g. redirect hop), links request_id
        without consuming an additional asset count.
        
        Returns True if capacity was reserved or already held.
        Returns False if static asset count budget is exhausted.
        """
        with self._lock:
            # Check if this logical asset is already tracked
            if logical_asset_id in self._active_assets:
                state = self._active_assets[logical_asset_id]
                state.request_ids.add(request_id)
                self._request_to_asset_map[request_id] = logical_asset_id
                return True

            # Check if adding this new asset exceeds max_asset_count
            effective_count = self.budget.current_asset_count + self._reserved_count
            if effective_count >= self.budget.asset_track.max_asset_count:
                logger.debug(
                    "Asset count ceiling exhausted: effective=%d, max=%d",
                    effective_count,
                    self.budget.asset_track.max_asset_count,
                )
                return False

            # Create state and reserve capacity
            state = AssetState(
                logical_asset_id=logical_asset_id,
                initial_url=url,
                resource_type=resource_type,
                request_ids={request_id},
            )
            self._active_assets[logical_asset_id] = state
            self._request_to_asset_map[request_id] = logical_asset_id
            self._reserved_count += 1
            return True

    def get_logical_asset_id(self, request_id: str) -> Optional[str]:
        """Maps a physical request ID to its logical asset ID."""
        with self._lock:
            return self._request_to_asset_map.get(request_id)

    def link_redirect_request(self, old_request_id: str, new_request_id: str) -> Optional[str]:
        """
        Links a subsequent redirect request ID to an existing logical asset.
        Ensures a redirect chain is tracked under the same logical asset identity.
        """
        with self._lock:
            logical_id = self._request_to_asset_map.get(old_request_id)
            if logical_id and logical_id in self._active_assets:
                self._active_assets[logical_id].request_ids.add(new_request_id)
                self._request_to_asset_map[new_request_id] = logical_id
                return logical_id
            return None

    # ----------------------------------------------------------------------
    # Progressive Chunk Admission
    # ----------------------------------------------------------------------

    def can_admit_chunk(self, logical_asset_id: str, chunk_size_bytes: int) -> bool:
        """
        Evaluates whether admitting chunk_size_bytes would breach the shared asset byte quota.
        Accounts for uncommitted in-flight bytes from all concurrent active downloads.
        """
        with self._lock:
            state = self._active_assets.get(logical_asset_id)
            if not state or state.is_finalized or state.is_aborted:
                return False

            # Aggregate in-flight uncommitted bytes across ALL active downloads
            aggregate_in_flight = sum(
                a.admitted_bytes for a in self._active_assets.values()
                if not a.is_finalized and not a.is_aborted
            )
            hypothetical_additional = aggregate_in_flight + chunk_size_bytes

            # Check memory safety buffer ceiling
            if self._total_active_buffer_bytes + chunk_size_bytes > self.max_buffer_bytes:
                logger.warning("Active response buffer memory limit reached (%d bytes)", self.max_buffer_bytes)
                return False

            # Check against M1 DualTrackBudget semantics
            return self.budget.can_accept_asset_chunk(hypothetical_additional)

    def admit_chunk(self, logical_asset_id: str, chunk_size_bytes: int) -> bool:
        """
        Atomically checks and admits a byte chunk for an active asset download.
        Updates internal progressive byte counters.
        Returns True if chunk was admitted, False if budget exceeded.
        """
        with self._lock:
            if not self.can_admit_chunk(logical_asset_id, chunk_size_bytes):
                return False

            state = self._active_assets[logical_asset_id]
            state.admitted_bytes += chunk_size_bytes
            self._total_active_buffer_bytes += chunk_size_bytes
            return True

    # ----------------------------------------------------------------------
    # Finalization and Cleanup
    # ----------------------------------------------------------------------

    def finalize_asset(self, logical_asset_id: str, success: bool = True) -> bool:
        """
        Finalizes an asset download lifecycle exactly once:
        - If success=True: commits admitted bytes and asset count to M1 DualTrackBudget.
        - If success=False: commits partial admitted bytes to M1 budget and releases reservation.
        
        Returns True if finalization succeeded.
        Returns False if already finalized, unknown asset, or record_asset returned False.
        """
        with self._lock:
            state = self._active_assets.get(logical_asset_id)
            if not state:
                logger.debug("Cannot finalize unknown asset: %s", logical_asset_id)
                return False

            if state.is_finalized:
                logger.debug("Rejecting duplicate finalization for asset: %s", logical_asset_id)
                return False

            state.is_finalized = True
            state.is_aborted = not success

            # Release reserved count and buffer tracking
            self._reserved_count = max(0, self._reserved_count - 1)
            self._total_active_buffer_bytes = max(0, self._total_active_buffer_bytes - state.admitted_bytes)

            if success:
                # Commit full asset to M1 budget
                recorded = self.budget.record_asset(state.admitted_bytes)
                if not recorded:
                    logger.warning("M1 budget.record_asset() returned False on finalization for %s", logical_asset_id)
                    state.is_aborted = True
                    return False
                return True
            else:
                # Aborted asset: commit partial bytes if any were admitted
                if state.admitted_bytes > 0:
                    self.budget.record_asset(state.admitted_bytes)
                return True

    def release_reservation(self, logical_asset_id: str) -> None:
        """Releases an in-flight reservation without charging bytes (e.g. upon network error)."""
        with self._lock:
            state = self._active_assets.get(logical_asset_id)
            if state and not state.is_finalized:
                state.is_finalized = True
                state.is_aborted = True
                self._reserved_count = max(0, self._reserved_count - 1)
                self._total_active_buffer_bytes = max(0, self._total_active_buffer_bytes - state.admitted_bytes)

    # ----------------------------------------------------------------------
    # Observability & Metrics
    # ----------------------------------------------------------------------

    def get_active_asset_count(self) -> int:
        """Returns the number of currently active, in-flight assets."""
        with self._lock:
            return sum(1 for a in self._active_assets.values() if not a.is_finalized)

    def get_active_buffer_bytes(self) -> int:
        """Returns total uncommitted bytes currently in active buffers."""
        with self._lock:
            return self._total_active_buffer_bytes

    def get_asset_state(self, logical_asset_id: str) -> Optional[AssetState]:
        """Retrieves a copy of the state for a given asset ID."""
        with self._lock:
            return self._active_assets.get(logical_asset_id)
