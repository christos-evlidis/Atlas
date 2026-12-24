"""UI animation kinematics (spring physics and Bezier cursor flight)."""

from __future__ import annotations

import math
from dataclasses import dataclass


class Spring:
    """Critically/slightly underdamped spring for smooth UI animations."""

    def __init__(self, value: float, stiffness: float = 260.0, damping: float = 22.0) -> None:
        self.value = value
        self.target = value
        self.vel = 0.0
        self.stiffness = stiffness
        self.damping = damping

    def step(self, dt: float) -> float:
        dt = min(dt, 0.05)
        force = -self.stiffness * (self.value - self.target) - self.damping * self.vel
        self.vel += force * dt
        self.value += self.vel * dt
        return self.value


@dataclass
class Flight:
    """Quadratic Bezier flight plan for the animated drop cursor."""

    start_x: float
    start_y: float
    ctrl_x: float
    ctrl_y: float
    end_x: float
    end_y: float
    duration: float
    start_time: float

    @classmethod
    def plan(cls, sx: float, sy: float, tx: float, ty: float, now: float) -> "Flight":
        dx = tx - sx
        dy = ty - sy
        d = max(0.001, math.hypot(dx, dy))
        mx = (sx + tx) / 2.0
        my = (sy + ty) / 2.0
        nx, ny = -dy / d, dx / d
        if ny > 0 or (ny == 0 and nx > 0):
            nx, ny = -nx, -ny
        lift = min(d * 0.22, 110.0)
        cx = mx + nx * lift
        cy = my + ny * lift
        duration = min(max(d / 2800.0, 0.14), 0.25)
        return cls(sx, sy, cx, cy, tx, ty, duration, now)

    @staticmethod
    def ease(u: float) -> float:
        return 4 * u * u * u if u < 0.5 else 1 - ((-2 * u + 2) ** 3) / 2

    def progress(self, now: float) -> float:
        return min(max((now - self.start_time) / self.duration, 0.0), 1.0)

    def finished(self, now: float) -> bool:
        return now >= self.start_time + self.duration

    def point(self, e: float) -> tuple[float, float]:
        a = (1 - e) * (1 - e)
        b = 2 * (1 - e) * e
        c = e * e
        return (
            a * self.start_x + b * self.ctrl_x + c * self.end_x,
            a * self.start_y + b * self.ctrl_y + c * self.end_y,
        )

    def tangent(self, e: float) -> tuple[float, float]:
        return (
            2 * (1 - e) * (self.ctrl_x - self.start_x) + 2 * e * (self.end_x - self.ctrl_x),
            2 * (1 - e) * (self.ctrl_y - self.start_y) + 2 * e * (self.end_y - self.ctrl_y),
        )

    def pose(self, now: float) -> tuple[float, float, float, float]:
        u = self.progress(now)
        e = self.ease(u)
        x, y = self.point(e)
        tx, ty = self.tangent(e)
        angle = math.degrees(math.atan2(ty, tx)) + 135.0
        while angle > 180:
            angle -= 360
        while angle < -180:
            angle += 360
        w = math.sin(math.pi * u)
        tilt = max(-40.0, min(40.0, angle * w))
        scale = 1.0 + 0.14 * w
        return x, y, tilt, scale
