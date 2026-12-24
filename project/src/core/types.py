"""Shared value types used across providers, capture, and the agent loop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


@dataclass
class Message:
    """One chat message. `content` is plain text; images travel separately."""

    role: Literal["system", "user", "assistant"]
    content: str


@dataclass
class DisplayGeometry:
    """Where a captured display sits in global screen space."""

    display_id: int
    x: float
    y: float
    width_pt: float
    height_pt: float
    is_main: bool = True


@dataclass
class Frame:
    """One captured full-resolution screen frame."""

    width: int
    height: int
    t: float
    seq: int = 0
    display: DisplayGeometry | None = None
    changed: bool = True
    image: Any = None
