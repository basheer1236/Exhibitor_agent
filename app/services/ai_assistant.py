"""
AI Extraction Assistant.
Parses natural language extraction prompts (e.g., "Extract exhibitor names, booth numbers, and websites")
and maps them to candidate CSS selectors and structured Recipe configurations.
"""

from dataclasses import dataclass, field
import logging
import re
from typing import Any, Optional

from bs4 import BeautifulSoup
from app.extraction.dom.auto_detector import detect_repeated_structures, DetectedStructure
from app.extraction.recipes.models import (
    AttributeType,
    FieldSelector,
    PaginationConfig,
    RecipeConfig,
)

logger = logging.getLogger(__name__)

# Canonical field semantic mapping with plurals
FIELD_SYNONYMS = {
    "company_name": ["company", "companies", "company name", "company names", "exhibitor", "exhibitors", "name", "names", "title", "vendor", "vendors"],
    "booth": ["booth", "booths", "booth number", "booth numbers", "stand", "stands", "stand number", "stand numbers", "stall", "stalls"],
    "hall": ["hall", "halls", "pavilion", "pavilions", "building", "zone"],
    "website": ["website", "websites", "web", "url", "urls", "site", "sites", "homepage", "link", "links"],
    "email": ["email", "emails", "mail", "contact email", "e-mail"],
    "phone": ["phone", "phones", "telephone", "tel", "mobile"],
    "country": ["country", "countries", "location", "locations", "city", "cities", "state"],
    "description": ["description", "descriptions", "about", "bio", "summary", "profile text"],
    "category": ["category", "categories", "sector", "sectors", "industry", "industries", "tags"],
    "detail_url": ["profile url", "profile link", "detail link", "detail page", "more info link"],
}


@dataclass
class AssistantRecommendation:
    recipe: RecipeConfig
    matched_fields: list[str] = field(default_factory=list)
    unmatched_fields: list[str] = field(default_factory=list)
    explanation: str = ""


class AIExtractionAssistant:
    """Intelligent assistant for natural-language extraction prompt mapping."""

    @staticmethod
    def parse_requested_fields(prompt: str) -> list[str]:
        """Identifies requested canonical field names from natural language text."""
        prompt_lower = prompt.lower()
        requested: list[str] = []

        for field_name, synonyms in FIELD_SYNONYMS.items():
            for syn in synonyms:
                pattern = r"\b" + re.escape(syn) + r"\b"
                if re.search(pattern, prompt_lower):
                    if field_name not in requested:
                        requested.append(field_name)
                    break

        if not requested:
            # Fallback to defaults
            requested = ["company_name", "booth", "website"]

        return requested

    @staticmethod
    def build_recipe_from_prompt(
        prompt: str,
        html: str,
        target_url: str,
        recipe_name: str = "AI Generated Recipe",
    ) -> AssistantRecommendation:
        """
        Analyzes DOM and returns a complete scraping Recipe matching the prompt.
        """
        requested_fields = AIExtractionAssistant.parse_requested_fields(prompt)
        candidates = detect_repeated_structures(html, source_url=target_url)

        if not candidates:
            # Fallback to generic card structure
            return AssistantRecommendation(
                recipe=RecipeConfig(
                    recipe_id="",
                    name=recipe_name,
                    target_url=target_url,
                    container_selector="div.card, .item, tr",
                    fields=[
                        FieldSelector(name="company_name", selector="h3, .title, a", attribute=AttributeType.TEXT, required=True),
                    ],
                ),
                matched_fields=["company_name"],
                unmatched_fields=[f for f in requested_fields if f != "company_name"],
                explanation="No strong repeating pattern detected. Fallback selector assigned.",
            )

        # Pick the best candidate structure
        best_candidate = candidates[0]
        detected_fields_map = {f.name: f for f in best_candidate.fields}

        matched_field_selectors: list[FieldSelector] = []
        matched_names: list[str] = []
        unmatched_names: list[str] = []

        for req in requested_fields:
            if req in detected_fields_map:
                df = detected_fields_map[req]
                attr = AttributeType.HREF if df.attribute == "href" else AttributeType.SRC if df.attribute == "src" else AttributeType.TEXT
                matched_field_selectors.append(
                    FieldSelector(
                        name=req,
                        selector=df.selector,
                        attribute=attr,
                        required=(req == "company_name"),
                    )
                )
                matched_names.append(req)
            else:
                unmatched_names.append(req)

        # If company_name was requested but not found under that exact key, use the first text heading
        if "company_name" in requested_fields and "company_name" not in matched_names:
            matched_field_selectors.insert(
                0,
                FieldSelector(
                    name="company_name",
                    selector="h1, h2, h3, h4, .title, .name",
                    attribute=AttributeType.TEXT,
                    required=True,
                )
            )
            matched_names.append("company_name")
            if "company_name" in unmatched_names:
                unmatched_names.remove("company_name")

        recipe = RecipeConfig(
            recipe_id="",
            name=recipe_name,
            target_url=target_url,
            container_selector=best_candidate.container_selector,
            fields=matched_field_selectors,
            pagination=PaginationConfig(),
        )

        explanation = (
            f"Detected {best_candidate.structure_type} container matching '{best_candidate.container_selector}' "
            f"with {best_candidate.item_count} items. "
            f"Automatically mapped {len(matched_names)} fields ({', '.join(matched_names)}). "
        )
        if unmatched_names:
            explanation += f"Fields needing verification or not explicitly visible: {', '.join(unmatched_names)}."

        return AssistantRecommendation(
            recipe=recipe,
            matched_fields=matched_names,
            unmatched_fields=unmatched_names,
            explanation=explanation,
        )
