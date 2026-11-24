"""
Recipe storage and lifecycle manager.
Persists recipe configurations as structured JSON files with in-memory caching.
"""

import datetime
import json
import logging
import os
from pathlib import Path
from typing import Optional
import uuid

from app.extraction.recipes.models import RecipeConfig

logger = logging.getLogger(__name__)

# Determine safe writable storage location
_DEFAULT_DIR = Path(os.environ.get("RECIPES_DIR", Path.home() / ".gemini" / "antigravity" / "scratch" / "recipes"))
try:
    _DEFAULT_DIR.mkdir(parents=True, exist_ok=True)
    RECIPES_DIR = _DEFAULT_DIR
except Exception:
    RECIPES_DIR = Path.cwd() / "recipes"

# In-memory recipe store
_MEMORY_RECIPES: dict[str, RecipeConfig] = {}


class RecipeManager:
    """Manages creation, loading, updating, and listing of scraping recipes."""

    @staticmethod
    def save_recipe(recipe: RecipeConfig) -> RecipeConfig:
        """Saves or updates a recipe in memory and disk."""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if not recipe.recipe_id:
            recipe.recipe_id = f"rec_{uuid.uuid4().hex[:10]}"
        if not recipe.created_at:
            recipe.created_at = now
        recipe.updated_at = now

        _MEMORY_RECIPES[recipe.recipe_id] = recipe

        try:
            RECIPES_DIR.mkdir(parents=True, exist_ok=True)
            file_path = RECIPES_DIR / f"{recipe.recipe_id}.json"
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(recipe.model_dump(), f, indent=2, ensure_ascii=False)
            logger.info(f"Saved recipe '{recipe.name}' [{recipe.recipe_id}] to {file_path}")
        except Exception as e:
            logger.debug(f"Disk save skipped ({e}), preserved in memory.")

        return recipe

    @staticmethod
    def get_recipe(recipe_id: str) -> Optional[RecipeConfig]:
        """Loads a recipe by its ID."""
        if recipe_id in _MEMORY_RECIPES:
            return _MEMORY_RECIPES[recipe_id]

        file_path = RECIPES_DIR / f"{recipe_id}.json"
        if file_path.is_file():
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                rec = RecipeConfig(**data)
                _MEMORY_RECIPES[recipe_id] = rec
                return rec
            except Exception as e:
                logger.error(f"Error loading recipe {recipe_id}: {e}")

        return None

    @staticmethod
    def list_recipes() -> list[RecipeConfig]:
        """Lists all stored recipes ordered by updated_at descending."""
        recipes_map = dict(_MEMORY_RECIPES)

        if RECIPES_DIR.is_dir():
            for p in RECIPES_DIR.glob("*.json"):
                if p.stem not in recipes_map:
                    try:
                        with open(p, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        recipes_map[p.stem] = RecipeConfig(**data)
                    except Exception as e:
                        logger.warning(f"Skipping invalid recipe file {p}: {e}")

        all_recipes = list(recipes_map.values())
        all_recipes.sort(key=lambda r: r.updated_at or "", reverse=True)
        return all_recipes

    @staticmethod
    def delete_recipe(recipe_id: str) -> bool:
        """Deletes a recipe by ID."""
        deleted = False
        if recipe_id in _MEMORY_RECIPES:
            del _MEMORY_RECIPES[recipe_id]
            deleted = True

        file_path = RECIPES_DIR / f"{recipe_id}.json"
        if file_path.is_file():
            try:
                file_path.unlink()
                deleted = True
            except Exception as e:
                logger.warning(f"Could not delete file {file_path}: {e}")

        return deleted
