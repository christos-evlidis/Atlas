"""Screenshot pixels -> global display points."""

from __future__ import annotations

from dataclasses import dataclass

from ..core.types import DisplayGeometry, Frame


@dataclass(frozen=True)
class Mapping:
    shot_w: int
    shot_h: int
    origin_x: float
    origin_y: float
    width_pt: float
    height_pt: float
    display_id: int = 0

    @classmethod
    def for_frame(cls, frame: Frame) -> "Mapping":
        d = frame.display or DisplayGeometry(0, 0.0, 0.0, float(frame.width), float(frame.height))
        return cls(frame.width, frame.height, d.x, d.y, d.width_pt, d.height_pt, d.display_id)

    def to_global(self, x: float, y: float) -> tuple[float, float]:
        x = min(max(x, 0), self.shot_w - 1)
        y = min(max(y, 0), self.shot_h - 1)
        gx = self.origin_x + (x + 0.5) * self.width_pt / self.shot_w
        gy = self.origin_y + (y + 0.5) * self.height_pt / self.shot_h
        return round(gx, 1), round(gy, 1)
