"""Provider contract shared by every model adapter."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol, Sequence, runtime_checkable

from ..core.types import Frame, Message

__all__ = [
    "Provider",
    "ProviderError",
    "StreamTiming",
]


class ProviderError(RuntimeError):
    """Raised for transport or protocol errors."""

    def __init__(self, *args: object, status: int | None = None) -> None:
        super().__init__(*args)
        self.status = status


@dataclass
class StreamTiming:
    """Wall-clock marks (time.monotonic seconds) for one streamed request."""

    request_start: float = field(default_factory=time.monotonic)
    first_token_at: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None

    def mark_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = time.monotonic()


@runtime_checkable
class Provider(Protocol):
    name: str

    def stream(
        self,
        messages: Sequence[Message],
        *,
        images: Sequence[Frame] = (),
        max_tokens: int = 0,
    ) -> AsyncIterator[str]:
        """Yield text deltas."""
        ...
