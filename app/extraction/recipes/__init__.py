"""
Recipe extraction package for SimpleScraper-equivalent workflows.
"""
from app.extraction.recipes.models import RecipeConfig, FieldSelector, PaginationConfig, RecipeExecutionResult
from app.extraction.recipes.manager import RecipeManager
from app.extraction.recipes.executor import RecipeExecutor

__all__ = [
    "RecipeConfig",
    "FieldSelector",
    "PaginationConfig",
    "RecipeExecutionResult",
    "RecipeManager",
    "RecipeExecutor",
]
