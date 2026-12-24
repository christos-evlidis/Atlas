"""Gemini AI provider factory."""

from __future__ import annotations

from ..core.env import active_gemini_model
from .base import Provider
from .gemini.client import GeminiProvider


def create_provider(model: str | None = None) -> Provider:
    """Instantiate the Gemini AI provider."""
    return GeminiProvider(model=model or active_gemini_model())
