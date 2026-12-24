"""Command -> list of OS input events."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..agent.commands import Command
from .coords import Mapping
from .keys import MODIFIERS


@dataclass
class OSEvent:
    kind: str  # mouse_move | mouse_down | mouse_up | mouse_drag | key_down | key_up | scroll | unicode | sleep
    x: float | None = None
    y: float | None = None
    button: str = "left"
    key: str | None = None
    text: str | None = None
    dx: int = 0
    dy: int = 0
    ms: int = 0


@dataclass
class HeldState:
    keys: list[str] = field(default_factory=list)
    button: str | None = None


SCROLL_PX_PER_LINE = 40


def plan_events(cmd: Command, mapping: Mapping | None, held: HeldState) -> list[OSEvent]:
    """Translate one command into low-level OS events. Mutates `held` for hold/release."""
    a = cmd.args
    v = cmd.verb
    if v in {"move", "click", "double", "scroll", "drag"} and mapping is None:
        raise ValueError("pointer command without a frame mapping")

    if v == "move":
        x, y = mapping.to_global(a["x"], a["y"])
        if held.button:
            return [OSEvent("mouse_drag", x, y, button=held.button)]
        return [OSEvent("mouse_move", x, y)]

    if v in {"click", "double"}:
        x, y = mapping.to_global(a["x"], a["y"])
        button = a.get("button", "left")
        count = 2 if v == "double" else a.get("count", 1)
        evs = [OSEvent("mouse_move", x, y)]
        for _ in range(count):
            evs.append(OSEvent("mouse_down", x, y, button=button))
            evs.append(OSEvent("mouse_up", x, y, button=button))
        return evs

    if v == "drag":
        x1, y1 = mapping.to_global(a["x1"], a["y1"])
        x2, y2 = mapping.to_global(a["x2"], a["y2"])
        evs = [OSEvent("mouse_move", x1, y1), OSEvent("mouse_down", x1, y1), OSEvent("sleep", ms=50)]
        steps = 8
        for i in range(1, steps + 1):
            evs.append(OSEvent("mouse_drag", x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps))
            evs.append(OSEvent("sleep", ms=12))
        evs.append(OSEvent("mouse_up", x2, y2))
        return evs

    if v == "scroll":
        x, y = mapping.to_global(a["x"], a["y"])
        # Positive dy from model means scroll down; SendInput expects negative wheel delta.
        lines_y = -round(a["dy"] / SCROLL_PX_PER_LINE) if a["dy"] else 0
        lines_x = -round(a["dx"] / SCROLL_PX_PER_LINE) if a["dx"] else 0
        if a["dy"] and lines_y == 0:
            lines_y = -1 if a["dy"] > 0 else 1
        if a["dx"] and lines_x == 0:
            lines_x = -1 if a["dx"] > 0 else 1
        return [OSEvent("mouse_move", x, y), OSEvent("scroll", x, y, dx=lines_x, dy=lines_y)]

    if v == "type":
        text = a["text"]
        return [OSEvent("unicode", text=text)] if text else []

    if v == "press":
        keys = a["keys"]
        mods = [k for k in keys if k in MODIFIERS]
        mains = [k for k in keys if k not in MODIFIERS]
        evs = [OSEvent("key_down", key=m) for m in mods]
        for k in mains:
            evs.append(OSEvent("key_down", key=k))
            evs.append(OSEvent("key_up", key=k))
        for m in reversed(mods):
            evs.append(OSEvent("key_up", key=m))
        return evs

    if v == "hold" and a["key"] == "mouse":
        if held.button:
            return []
        held.button = a.get("button", "left")
        return [OSEvent("mouse_down", button=held.button)]

    if v == "release" and a["key"] == "mouse":
        if not held.button:
            return []
        button, held.button = held.button, None
        return [OSEvent("mouse_up", button=button)]

    if v == "hold":
        k = a["key"]
        if k in held.keys:
            return []
        held.keys.append(k)
        return [OSEvent("key_down", key=k)]

    if v == "release":
        k = a["key"]
        if k == "all":
            return release_all(held)
        if k not in held.keys:
            return []
        held.keys.remove(k)
        return [OSEvent("key_up", key=k)]

    if v == "wait":
        return [OSEvent("sleep", ms=a["ms"])]

    return []


def release_all(held: HeldState) -> list[OSEvent]:
    """Emit release events for all held mouse buttons and keys."""
    evs = []
    if held.button:
        evs.append(OSEvent("mouse_up", button=held.button))
        held.button = None
    while held.keys:
        evs.append(OSEvent("key_up", key=held.keys.pop()))
    return evs
