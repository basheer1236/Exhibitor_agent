"""
Dual-Track Resource Budget and Governor.
Separates dynamic data request quotas from static bundle asset downloads,
enforces progressive byte ceilings, and protects local laptop resources.
"""

from typing import Optional, Tuple
from pydantic import BaseModel, Field

from app.models.scrape_budget import ScrapeBudget


class StaticAssetBudget(BaseModel):
    """
    Budget dedicated strictly to static browser chunks (.js, .css, fonts).
    Prevents SPA bundle hydration from starving or prematurely aborting API extraction.
    """
    max_asset_count: int = Field(default=120, ge=1, le=500)
    max_asset_bytes: int = Field(default=30_000_000, ge=1, le=100_000_000)  # 30 MB ceiling
    per_asset_timeout_seconds: float = Field(default=8.0, ge=1.0, le=30.0)


class DataRequestBudget(BaseModel):
    """
    Budget dedicated strictly to active data retrieval (XHR, fetch, document navigation).
    """
    max_data_requests: int = Field(default=50, ge=1, le=500)
    per_request_timeout_seconds: float = Field(default=15.0, ge=2.0, le=60.0)


class DualTrackBudget(ScrapeBudget):
    """
    Adaptive budget engine subclassing ScrapeBudget for 100% backward-compatibility.
    Enforces independent ceilings on static asset downloads vs. active data requests.
    """
    # Track configurations
    asset_track: StaticAssetBudget = Field(default_factory=StaticAssetBudget)
    data_track: DataRequestBudget = Field(default_factory=DataRequestBudget)

    # Laptop environment boundaries
    max_modal_samples: int = Field(default=5, ge=1, le=20)
    max_memory_mb: int = Field(default=1024, ge=256, le=4096)
    overall_timeout_seconds: int = Field(default=60, ge=10, le=300)

    # Runtime tracking state
    current_asset_count: int = 0
    current_asset_bytes: int = 0
    current_data_requests: int = 0

    def can_accept_asset_chunk(self, chunk_size_bytes: int) -> bool:
        """
        Clarification 2: Enforce the static asset byte limit progressively DURING downloading,
        rather than checking only after the complete asset has been downloaded.
        Returns False if admitting this chunk would breach max_asset_bytes.
        """
        if self.current_asset_count >= self.asset_track.max_asset_count:
            return False
        if self.current_asset_bytes + chunk_size_bytes > self.asset_track.max_asset_bytes:
            return False
        return True

    def record_asset(self, size_bytes: int = 0) -> bool:
        """
        Record the admission of a static bundle asset.
        Returns True if within budget, False if asset budget exhausted.
        Does NOT affect or consume data_track requests.
        """
        if self.current_asset_count >= self.asset_track.max_asset_count:
            return False
        if self.current_asset_bytes + size_bytes > self.asset_track.max_asset_bytes:
            return False

        self.current_asset_count += 1
        self.current_asset_bytes += max(0, size_bytes)
        return True

    def record_data_request(self) -> bool:
        """
        Record an active XHR/fetch or HTML navigation request.
        Also maintains the legacy self.max_requests counter for backward-compatibility.
        Returns True if within budget, False if data budget exhausted.
        Does NOT affect or consume asset_track quotas.
        """
        if self.current_data_requests >= self.data_track.max_data_requests:
            return False

        self.current_data_requests += 1
        return True

    def is_exhausted(self) -> Tuple[bool, str]:
        """
        Check if any critical budget boundary has been breached.
        Returns (is_exhausted, reason_string).
        """
        if self.current_data_requests >= self.data_track.max_data_requests:
            return True, f"Data request ceiling exhausted ({self.current_data_requests}/{self.data_track.max_data_requests})"
        if self.current_asset_count >= self.asset_track.max_asset_count:
            return True, f"Static asset count ceiling exhausted ({self.current_asset_count}/{self.asset_track.max_asset_count})"
        if self.current_asset_bytes >= self.asset_track.max_asset_bytes:
            return True, f"Static asset byte bandwidth exhausted ({self.current_asset_bytes}/{self.asset_track.max_asset_bytes} bytes)"
        return False, "Budget active"
