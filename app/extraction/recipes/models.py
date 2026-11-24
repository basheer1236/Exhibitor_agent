"""
Data models for scraping recipes, field rules, and execution results.
"""

from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class AttributeType(str, Enum):
    TEXT = "text"
    HREF = "href"
    SRC = "src"
    HTML = "html"
    VALUE = "value"


class PaginationType(str, Enum):
    NONE = "none"
    CLICK_NEXT = "click_next"
    INFINITE_SCROLL = "infinite_scroll"
    URL_PARAMETER = "url_parameter"


class FieldSelector(BaseModel):
    name: str = Field(..., description="Field column name e.g. company_name, booth, website")
    selector: str = Field(..., description="CSS selector relative to the container element")
    attribute: AttributeType = Field(default=AttributeType.TEXT, description="Target attribute")
    required: bool = Field(default=False, description="Whether this field must be present")
    default_value: Optional[str] = Field(default=None, description="Default value if not found")


class PaginationConfig(BaseModel):
    type: PaginationType = Field(default=PaginationType.NONE, description="Pagination strategy")
    next_selector: Optional[str] = Field(default=None, description="Selector for Next button or Load More")
    max_pages: int = Field(default=1, ge=1, le=100, description="Max pages to traverse")
    wait_seconds: float = Field(default=1.5, ge=0.5, le=15.0, description="Wait time after navigating")


class RecipeConfig(BaseModel):
    recipe_id: str = Field(..., description="Unique alphanumeric identifier")
    name: str = Field(..., description="Human-readable recipe title")
    description: Optional[str] = Field(default="", description="Optional recipe notes")
    target_url: str = Field(..., description="Base target directory URL")
    container_selector: str = Field(..., description="CSS selector matching repeated item containers")
    fields: list[FieldSelector] = Field(default_factory=list, description="List of fields to extract")
    pagination: PaginationConfig = Field(default_factory=PaginationConfig)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class RecipeExecutionResult(BaseModel):
    recipe_id: str
    target_url: str
    success: bool
    total_records: int
    pages_scraped: int
    duration_seconds: float
    records: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
