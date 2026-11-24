"""
Data contracts and IPC models for process-isolated extraction adapters.

Defines WorkerRecordDict, WorkerMessage, and ExtractionResult.
Ensures process communication payloads are strictly serializable and validated at runtime.
"""

from typing import Any, Dict, List, Optional
from typing_extensions import TypedDict
from pydantic import BaseModel, Field

from app.models.exhibitor import ExhibitorRecord


class WorkerRecordDict(TypedDict, total=False):
    """
    Serializable record dictionary emitted by parser workers across process boundaries.
    Mirrors the essential fields of ExhibitorRecord.
    """
    exhibitor_id: Optional[str]
    company_name: str
    description: Optional[str]
    website: Optional[str]
    email: Optional[str]
    emails: List[str]
    phone: Optional[str]
    phones: List[str]
    address: Optional[str]
    country: Optional[str]
    city: Optional[str]
    state: Optional[str]
    booth: Optional[str]
    hall: Optional[str]
    category: List[str]
    products: List[str]
    detail_url: Optional[str]
    source_url: str
    confidence: float
    raw_fields: Optional[Dict[str, Any]]


class WorkerMessage(BaseModel):
    """
    Explicit worker message protocol transmitted from the worker process to the coordinator.
    Validated at runtime to eliminate malformed payloads and silent failures.
    """
    status: str = Field(..., description="Worker execution status: 'SUCCESS' or 'ERROR'")
    records: List[Dict[str, Any]] = Field(default_factory=list, description="Extracted raw record dicts")
    error: Optional[str] = Field(None, description="Error message if worker execution failed")
    error_type: Optional[str] = Field(None, description="Exception class name if worker failed")
    worker_pid: Optional[int] = Field(None, description="Operating system process ID of the worker")
    metrics: Dict[str, Any] = Field(default_factory=dict, description="Worker execution metrics (timing, memory)")


class ExtractionResult(BaseModel):
    """
    Parent-process result contract encapsulating extraction output and execution metadata.
    """
    records: List[ExhibitorRecord] = Field(default_factory=list, description="Validated ExhibitorRecord instances")
    status: str = Field(..., description="Result status: 'SUCCESS', 'ERROR', 'TIMEOUT', or 'CRASH'")
    error_message: Optional[str] = Field(None, description="Diagnostic error description if unsuccessful")
    metrics: Dict[str, Any] = Field(default_factory=dict, description="Telemetry including duration_ms and pid")


class ExtractionComparison(BaseModel):
    """
    Diagnostic comparison capturing differential metrics between extraction engines.
    Does not alter final output or persistence.
    """
    legacy_count: int = 0
    scrapling_count: int = 0
    reconciled_count: int = 0
    legacy_only_count: int = 0
    scrapling_only_count: int = 0
    matched_count: int = 0
    duplicate_count: int = 0
    field_differences_count: int = 0
    conflicts_detected: int = 0
    reconciliation_outcome: str = "EMPTY"
    legacy_duration_ms: float = 0.0
    scrapling_duration_ms: float = 0.0
    reconciliation_duration_ms: float = 0.0
    total_duration_ms: float = 0.0
    errors: List[str] = Field(default_factory=list)

