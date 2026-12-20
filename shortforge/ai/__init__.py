"""Local AI layer (Ollama): analysis, scripts, SEO, thumbnails."""

from .ollama import (
    OllamaClient, OllamaError, OllamaUnavailable, OllamaModelMissing,
    SETUP_INSTRUCTIONS, validate_schema, _extract_json,
)
from .analysis import analyze_repository, extract_repo_facts, run_analysis
from .script_gen import generate_script, pick_strongest_hook, count_words
from .seo import generate_seo_bundle, generate_thumbnail_prompt

__all__ = [
    "OllamaClient", "OllamaError", "OllamaUnavailable", "OllamaModelMissing",
    "SETUP_INSTRUCTIONS", "validate_schema", "_extract_json",
    "analyze_repository", "extract_repo_facts", "run_analysis",
    "generate_script", "pick_strongest_hook", "count_words",
    "generate_seo_bundle", "generate_thumbnail_prompt",
]
