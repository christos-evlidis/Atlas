"""Minimal runtime configuration for Windows Atlas."""

from __future__ import annotations

from dataclasses import dataclass, field

from .env import active_gemini_model


@dataclass
class Config:
    model: str = field(default_factory=active_gemini_model)

    fps: float = 15.0
    change_threshold: float = 1.5
    heartbeat_s: float = 2.0
    ring_size: int = 8
    display: int = 0

    max_turns: int = 50
    max_seconds: float = 600.0
    max_tokens: int = 0
    app_response_timeout_s: float = 0.75
    coordinate_space: str = "norm1000"
