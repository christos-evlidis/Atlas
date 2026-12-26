"""Animated unified liquid-glass reply bubbles that extrude from and absorb into the top Atlas."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

from PyQt6.QtCore import QRectF, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QGraphicsDropShadowEffect, QWidget

from ..core.logger import log_flow
from ..core.win32 import exclude_from_capture
from .motion import Spring


@dataclass
class _ReplyLineItem:
    text: str
    target_w: float
    created_at: float
    ttl_s: float
    expire_at: float = 0.0
    dismiss_at: float | None = None
    stage: str = "queued"  # "queued" | "open" | "separating" | "absorbing"
    shown_chars: float = 0.0
    text_alpha: Spring = field(default_factory=lambda: Spring(0.0, stiffness=320.0, damping=28.0))
    atlas_w: Spring = field(default_factory=lambda: Spring(112.0, stiffness=220.0, damping=22.0))
    offset_y: Spring = field(default_factory=lambda: Spring(0.0, stiffness=250.0, damping=23.0))
    sep: Spring = field(default_factory=lambda: Spring(0.0, stiffness=210.0, damping=22.0))


def build_connected_atlass_path(
    boxes: list[tuple[float, float, float, float]],
    _neck_seps: list[float] | None = None,
) -> QPainterPath:
    """Union true rounded capsules with pronounced liquid seam fillets while preserving round caps."""
    path = QPainterPath()
    for i, (px, py, pw, ph) in enumerate(boxes):
        r = ph / 2.0
        cap = QPainterPath()
        cap.addRoundedRect(QRectF(px, py, pw, ph), r, r)
        path = cap if path.isEmpty() else path.united(cap)

        if i > 0:
            ux, uy, uw, uh = boxes[i - 1]
            ym = (uy + uh + py) * 0.5
            u_right, p_right = ux + uw, px + pw
            u_left, p_left = ux, px
            patch = QPainterPath()

            if abs(p_right - u_right) <= 28.0:
                # Exact G1-tangent concave liquid fillet bridging the two round caps smoothly.
                ang = math.radians(28.0)
                ca, sa = math.cos(ang), math.sin(ang)
                cy_u, cy_p = uy + uh * 0.5, py + ph * 0.5
                ru, rp = uh * 0.5, ph * 0.5
                x1r, y1r = (u_right - ru) + ru * ca, cy_u + ru * sa
                x2r, y2r = (p_right - rp) + rp * ca, cy_p - rp * sa
                x1l, y1l = (u_left + ru) - ru * ca, y1r
                x2l, y2l = (p_left + rp) - rp * ca, y2r
                ym = (y1r + y2r) * 0.5
                # Follow the circle tangent direction (-sin, cos) into the waist.
                t_len = max(3.5, (y2r - y1r) * 0.42)
                c1rx, c1ry = x1r - t_len * sa, y1r + t_len * ca
                c2rx, c2ry = x2r - t_len * sa, y2r - t_len * ca
                c1lx, c1ly = x1l + t_len * sa, y1l + t_len * ca
                c2lx, c2ly = x2l + t_len * sa, y2l - t_len * ca
                patch.moveTo(x1l, y1l)
                patch.lineTo(x1r, y1r)
                patch.cubicTo(c1rx, c1ry, c2rx, c2ry, x2r, y2r)
                patch.lineTo(x2l, y2l)
                patch.cubicTo(c2lx, c2ly, c1lx, c1ly, x1l, y1l)
                patch.closeSubpath()
                path = path.united(patch)
            else:
                # Wider/narrower pair: add smooth 12px concave liquid fillets at both junctions.
                narrow_l = max(p_left, u_left)
                narrow_r = min(p_right, u_right)
                wide_y = uy + uh if uw > pw else py
                narrow_cy = py + r if uw > pw else uy + uh / 2.0
                seam_y = (wide_y + narrow_cy) * 0.5
                f = 12.0
                patch.moveTo(narrow_l - f, wide_y)
                patch.lineTo(narrow_r + f, wide_y)
                patch.quadTo(narrow_r + 1.5, wide_y, narrow_r - 1.5, seam_y)
                patch.lineTo(narrow_l + 1.5, seam_y)
                patch.quadTo(narrow_l - 1.5, wide_y, narrow_l - f, wide_y)
                patch.closeSubpath()
                path = path.united(patch)
    return path


class ReplySurface(QWidget):
    """Unified frosted glass surface with subtle Gaussian drop shadow."""

    def __init__(self, parent: ReplyAtlas) -> None:
        super().__init__(parent)
        self._owner = parent
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.shadow = QGraphicsDropShadowEffect(self)
        self.shadow.setOffset(0.0, 3.0)
        self.shadow.setBlurRadius(16.0)
        self.shadow.setColor(QColor(12, 24, 48, 56))
        self.setGraphicsEffect(self.shadow)

    def paintEvent(self, _event) -> None:
        self._owner.paint_reply_surface(self)


class ReplyAtlas(QWidget):
    """Unified liquid-glass reply stack that extrudes from and merges back into the top Atlas."""

    CANVAS_W = 540
    ATLAS_H = 34.0
    ATLAS_STEP = 31.0  # 3px overlap + liquid fillets morph edges cleanly while keeping round caps
    TOP_PAD = 17.0  # Matches DynamicAtlas py=(68-34)/2 at window y=-6
    BASE_Y = TOP_PAD + 44.0  # Detached 10px below top Atlas at rest (top Atlas is at y=17..51)
    MAX_ATLAS_W = 480.0
    CANVAS_H = 440
    _SNAP_SEP = 0.72

    def __init__(self, screen_w: int, screen_h: int) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(self.CANVAS_W, self.CANVAS_H)

        self.follow_anchor(screen_w // 2, -6)
        self._surface = ReplySurface(self)
        self._surface.setGeometry(0, 0, self.CANVAS_W, self.CANVAS_H)

        self._font = QFont("Segoe UI Variable Display", 11, QFont.Weight.DemiBold)
        self._font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.25)
        self._items: list[_ReplyLineItem] = []
        self._stream_active = False
        self._top_atlas_w = 112.0
        self._glow_rgb: tuple[int, int, int] | None = None
        self._glow_alpha = 0.0
        self._last_t = time.monotonic()

        self.hide()

    def is_active(self) -> bool:
        return bool(self._items)

    def is_absorbing(self) -> bool:
        return any(it.stage == "absorbing" for it in self._items)

    def sync_top_atlas(self, top_w: float, glow_rgb: tuple[int, int, int] | None, glow_alpha: float) -> None:
        self._top_atlas_w = top_w
        self._glow_rgb = glow_rgb
        self._glow_alpha = glow_alpha
        if self.is_absorbing() and glow_rgb is not None and glow_alpha > 0.02:
            r, g, b = glow_rgb
            self._surface.shadow.setOffset(0.0, 0.0)
            self._surface.shadow.setBlurRadius(12.0 + 4.0 * glow_alpha)
            self._surface.shadow.setColor(QColor(r, g, b, int(135 * glow_alpha)))
        else:
            self._surface.shadow.setOffset(0.0, 3.0)
            self._surface.shadow.setBlurRadius(16.0)
            self._surface.shadow.setColor(QColor(12, 24, 48, 58))

    def follow_anchor(self, center_x: int, top_y: int) -> None:
        self.move(center_x - self.CANVAS_W // 2, top_y)

    def showEvent(self, event) -> None:
        exclude_from_capture(int(self.winId()))
        super().showEvent(event)

    def wrap_into_lines(self, text: str) -> list[str]:
        """Split `text` into clean word-wrapped lines that each fit inside MAX_ATLAS_W."""
        fm = QFontMetrics(self._font)
        max_text_w = int(self.MAX_ATLAS_W - 36.0)
        words = text.split()
        if not words:
            return []
        lines: list[str] = []
        cur = words[0]
        for w in words[1:]:
            cand = f"{cur} {w}"
            if fm.horizontalAdvance(cand) <= max_text_w:
                cur = cand
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
        return lines[:10]

    def stream_reply(self, text: str) -> None:
        clean = " ".join(text.strip().split())
        if not clean:
            return
        self._stream_active = True
        fm = QFontMetrics(self._font)
        now = time.monotonic()
        lines = self.wrap_into_lines(clean)
        for idx, ln in enumerate(lines):
            tw = max(124.0, min(self.MAX_ATLAS_W, float(fm.horizontalAdvance(ln) + 38.0)))
            if idx < len(self._items):
                item = self._items[idx]
                item.text = ln
                item.target_w = tw
                item.atlas_w.target = tw
                item.shown_chars = float(len(ln))
                item.stage = "open"
                item.text_alpha.target = 1.0
                item.dismiss_at = None
                item.expire_at = now + item.ttl_s
            else:
                item = _ReplyLineItem(
                    text=ln,
                    target_w=tw,
                    created_at=now,
                    ttl_s=3.4 + idx * 0.85,
                    stage="open",
                    shown_chars=float(len(ln)),
                )
                item.text_alpha.value = 1.0
                item.text_alpha.target = 1.0
                item.atlas_w.value = 112.0
                item.atlas_w.target = tw
                item.offset_y.value = self.BASE_Y + max(0, idx - 1) * self.ATLAS_STEP
                item.offset_y.target = self.BASE_Y + idx * self.ATLAS_STEP
                item.expire_at = now + item.ttl_s
                self._items.append(item)
        if len(self._items) > len(lines):
            self._items = self._items[: len(lines)]
        if not self.isVisible():
            self.show()

    def show_reply(self, text: str) -> None:
        clean = " ".join(text.strip().split())
        if not clean:
            self.dismiss()
            return
        if self._stream_active:
            self.stream_reply(clean)
            self._stream_active = False
            log_flow("reply", clean)
            return
        log_flow("reply", clean)

        fm = QFontMetrics(self._font)
        now = time.monotonic()
        lines = self.wrap_into_lines(clean)
        self._items = []
        for idx, ln in enumerate(lines):
            tw = max(124.0, min(self.MAX_ATLAS_W, float(fm.horizontalAdvance(ln) + 38.0)))
            item = _ReplyLineItem(
                text=ln,
                target_w=tw,
                created_at=now,
                ttl_s=3.4 + idx * 0.85,
                stage=("open" if idx == 0 else "queued"),
            )
            if idx == 0:
                item.text_alpha.target = 1.0
                item.atlas_w.value = 112.0
                item.atlas_w.target = tw
                item.offset_y.value = self.BASE_Y - 12.0
                item.offset_y.target = self.BASE_Y
                item.expire_at = now + item.ttl_s
            else:
                item.text_alpha.value = 0.0
                item.text_alpha.target = 0.0
                item.atlas_w.value = 104.0
                item.atlas_w.target = tw
                item.offset_y.value = self.BASE_Y + (idx - 1) * self.ATLAS_H
                item.offset_y.target = self.BASE_Y + idx * self.ATLAS_H
            self._items.append(item)

        if not self.isVisible():
            self.show()

    def dismiss(self) -> None:
        """Stagger liquid separation and absorption one by one."""
        now = time.monotonic()
        for idx, item in enumerate(self._items):
            if item.dismiss_at is None:
                item.dismiss_at = now + idx * 0.22

    def advance_animation(self) -> None:
        now = time.monotonic()
        dt = max(0.001, now - self._last_t)
        self._last_t = now

        if not self._items:
            if self.isVisible():
                self.hide()
            return

        # Sequential cascade: reveal the next queued atlas once the previous atlas finishes typing.
        for idx in range(1, len(self._items)):
            prev = self._items[idx - 1]
            cur = self._items[idx]
            if cur.stage == "queued" and prev.stage == "open" and prev.shown_chars >= len(prev.text):
                cur.stage = "open"
                cur.text_alpha.target = 1.0
                cur.atlas_w.value = prev.atlas_w.value
                cur.atlas_w.target = cur.target_w
                cur.offset_y.value = prev.offset_y.value
                cur.expire_at = now + cur.ttl_s

        y_cursor = self.BASE_Y
        kept: list[_ReplyLineItem] = []
        for idx, item in enumerate(self._items):
            if item.stage == "queued":
                if item.dismiss_at is not None and now >= item.dismiss_at:
                    continue
                if idx == 0 or self._items[idx - 1].stage in ("separating", "absorbing"):
                    continue
                item.offset_y.value = max(self.BASE_Y, y_cursor - self.ATLAS_H)
                kept.append(item)
                continue

            should_leave = (item.expire_at > 0 and now >= item.expire_at) or (
                item.dismiss_at is not None and now >= item.dismiss_at
            )
            if should_leave and item.stage == "open":
                item.stage = "separating"
                item.sep.target = 1.0
                item.text_alpha.target = 0.0  # Text fades away while separating & merging upward.
                item.atlas_w.target = max(108.0, item.target_w * 0.92)
            elif item.stage == "separating" and item.sep.value >= self._SNAP_SEP:
                item.stage = "absorbing"
                item.text_alpha.target = 0.0
                item.atlas_w.target = self._top_atlas_w
                item.offset_y.target = self.TOP_PAD  # Merges fluidly right back into the top Atlas container.

            if item.stage == "open":
                item.offset_y.target = y_cursor
                y_cursor += self.ATLAS_STEP
            elif item.stage == "separating":
                item.offset_y.target = y_cursor + 8.0 * item.sep.value
                y_cursor += self.ATLAS_STEP + 8.0 * item.sep.value

            item.text_alpha.step(dt)
            item.atlas_w.step(dt)
            item.offset_y.step(dt)
            item.sep.step(dt)
            if item.stage == "open" and item.shown_chars < len(item.text):
                item.shown_chars = min(float(len(item.text)), item.shown_chars + dt * 95.0)

            done_absorbing = item.stage == "absorbing" and item.offset_y.value <= self.TOP_PAD + 2.5
            if not done_absorbing:
                kept.append(item)

        self._items = kept
        if not self._items:
            if self.isVisible():
                self.hide()
            return
        if self.isVisible():
            self._surface.update()

    def draw_glass_shape(
        self,
        p: QPainter,
        shape: QPainterPath,
        items: list[_ReplyLineItem],
        boxes: list[tuple[float, float, float, float]],
    ) -> None:
        bounds = shape.boundingRect()
        p.setPen(Qt.PenStyle.NoPen)
        glass = QLinearGradient(bounds.left(), bounds.top(), bounds.left(), bounds.bottom())
        glass.setColorAt(0.0, QColor(255, 255, 255, 218))
        glass.setColorAt(0.55, QColor(242, 248, 255, 202))
        glass.setColorAt(1.0, QColor(226, 238, 255, 196))
        p.setBrush(QBrush(glass))
        p.drawPath(shape)

        p.setClipPath(shape)
        if self._glow_rgb is not None and self._glow_alpha > 0.01:
            r, g, b = self._glow_rgb
            p.setBrush(QColor(r, g, b, int(22 * self._glow_alpha)))
            p.drawPath(shape)

        sheen = QLinearGradient(bounds.left(), bounds.top(), bounds.left(), bounds.top() + self.ATLAS_H * 0.55)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 120))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(sheen))
        p.drawRect(QRectF(bounds.left(), bounds.top(), bounds.width(), self.ATLAS_H * 0.55))

        p.setFont(self._font)
        for item, (px, py, pw, ph) in zip(items, boxes):
            ia = max(0.0, min(1.0, item.text_alpha.value))
            visible_txt = item.text[: int(item.shown_chars)]
            if visible_txt and ia > 0.02:
                p.setPen(QColor(22, 32, 48, int(255 * ia)))
                p.drawText(QRectF(px + 14, py, pw - 28, ph), Qt.AlignmentFlag.AlignCenter, visible_txt)

        p.setClipping(False)
        rim = QLinearGradient(bounds.left(), bounds.top(), bounds.left(), bounds.bottom())
        if self._glow_rgb is not None and self._glow_alpha > 0.05:
            r, g, b = self._glow_rgb
            rim.setColorAt(0.0, QColor(255, 255, 255, 245))
            rim.setColorAt(1.0, QColor(r, g, b, int(150 * self._glow_alpha + 70)))
        else:
            rim.setColorAt(0.0, QColor(255, 255, 255, 245))
            rim.setColorAt(0.5, QColor(170, 195, 225, 155))
            rim.setColorAt(1.0, QColor(135, 165, 205, 170))
        p.setPen(QPen(QBrush(rim), 1.2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(shape)

    def paint_reply_surface(self, widget: QWidget) -> None:
        active = [it for it in self._items if it.stage != "queued"]
        if not active:
            return
        p = QPainter(widget)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        top_pw = max(84.0, self._top_atlas_w)
        top_box = ((self.CANVAS_W - top_pw) / 2.0, self.TOP_PAD, top_pw, self.ATLAS_H)

        # Group open/separating reply atlass together (detached from top Atlas at rest).
        reply_items: list[_ReplyLineItem] = []
        reply_boxes: list[tuple[float, float, float, float]] = []
        reply_seps: list[float] = []
        absorbing_items: list[tuple[_ReplyLineItem, tuple[float, float, float, float]]] = []

        for item in active:
            pw = max(84.0, item.atlas_w.value)
            box = ((self.CANVAS_W - pw) / 2.0, item.offset_y.value, pw, self.ATLAS_H)
            if item.stage == "absorbing":
                absorbing_items.append((item, box))
            else:
                if reply_items:
                    link_sep = max(reply_items[-1].sep.value, item.sep.value)
                    reply_seps.append(link_sep)
                reply_items.append(item)
                reply_boxes.append(box)

        if reply_items:
            reply_path = build_connected_atlass_path(reply_boxes, reply_seps)
            self.draw_glass_shape(p, reply_path, reply_items, reply_boxes)

        # Only attach to the main top Atlas while reply atlass are absorbing upward into it.
        if absorbing_items:
            top_path = QPainterPath()
            top_path.addRoundedRect(QRectF(*top_box), self.ATLAS_H / 2.0, self.ATLAS_H / 2.0)
            for _ab_item, (ax, ay, aw, ah) in absorbing_items:
                ab_path = QPainterPath()
                ab_path.addRoundedRect(QRectF(ax, ay, aw, ah), ah / 2.0, ah / 2.0)
                top_path = top_path.united(ab_path)
            self.draw_glass_shape(
                p,
                top_path,
                [it for it, _ in absorbing_items],
                [bx for _, bx in absorbing_items],
            )

        p.end()
