"""Top-center Dynamic Atlas widget + Qt entrypoint.

Modes:
    - idle:            Blue liquid line
    - listening:       15 live microphone speech bars
    - thinking/acting: 5 crisp blue rippling dots
    - done/err:        Green/red dots before fading back to the blue line

Click the top atlas while busy to cancel immediately, or while idle to talk.
"""

from __future__ import annotations

import math
import sys
import threading
import time
import traceback

from PyQt6.QtCore import QPoint, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QGraphicsDropShadowEffect, QMenu, QWidget

from src.agent.runner import WarmGuiRunner
from src.agent.session import AgentSession
from src.core.env import APP_DIR, load_env
from src.core.logger import log_flow
from src.core.mic import ContinuousMic
from src.core.wake import get_wake_spotter
from src.core.win32 import exclude_from_capture, replace_previous_instance, set_click_through

from .cursor import SystemCursorGuard
from .motion import Spring
from .overlay import DropOverlay
from .reply import ReplyAtlas

load_env(override=True)
ROOT = APP_DIR


class AtlasSurface(QWidget):
    """Frosted light liquid-glass atlas surface with smooth anti-aliased edges."""

    def __init__(self, parent: DynamicAtlas) -> None:
        super().__init__(parent)
        self._owner = parent
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.shadow = QGraphicsDropShadowEffect(self)
        self.shadow.setOffset(0.0, 3.0)
        self.shadow.setBlurRadius(16.0)
        self.shadow.setColor(QColor(12, 24, 48, 58))
        self.setGraphicsEffect(self.shadow)

    def paintEvent(self, _event) -> None:
        self._owner.paint_atlas_surface(self)


class DynamicAtlas(QWidget):
    """Top-center frosted glass atlas supporting simultaneous listening and tight status glow."""

    state_changed = pyqtSignal(str, str)
    reply_requested = pyqtSignal(str)
    reply_streamed = pyqtSignal(str)
    reply_dismissed = pyqtSignal()
    cursor_hide_req = pyqtSignal()
    cursor_restore_req = pyqtSignal()
    passthrough_req = pyqtSignal(bool)
    drop_fly_req = pyqtSignal(float, float, bool)
    drop_hide_req = pyqtSignal()

    CANVAS_W = 240
    CANVAS_H = 68
    ATLAS_H = 34.0
    BAR_COUNT = 21

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self.CANVAS_W, self.CANVAS_H)
        self.setToolTip("Atlas — Say 'Hey Atlas', click to talk, right-click for menu")

        screen = QApplication.primaryScreen()
        geo = screen.geometry() if screen else None
        self.screen_w = geo.width() if geo else 2560
        self.screen_h = geo.height() if geo else 1440
        self.move((self.screen_w - self.CANVAS_W) // 2, -6)

        self.surface = AtlasSurface(self)
        self.surface.setGeometry(0, 0, self.CANVAS_W, self.CANVAS_H)

        self.cursor_guard = SystemCursorGuard()
        self.reply_atlas = ReplyAtlas(self.screen_w, self.screen_h)
        self.drop_overlay = DropOverlay(on_hidden=self.cursor_guard.restore)

        self.state = "idle"
        self._error_until = 0.0
        self._passthrough = False
        self._pt_event = threading.Event()

        self._last_t = time.monotonic()
        self._atlas_w = Spring(112.0, stiffness=210.0, damping=24.0)
        self._line_alpha = Spring(1.0, stiffness=320.0, damping=28.0)
        self._bars_alpha = Spring(0.0, stiffness=320.0, damping=28.0)
        self._glow_alpha = Spring(0.0, stiffness=220.0, damping=24.0)
        self._error_mix = Spring(0.0, stiffness=260.0, damping=24.0)
        self._bar_heights = [Spring(3.0, stiffness=320.0, damping=20.0) for _ in range(self.BAR_COUNT)]

        exclude_from_capture(int(self.winId()))

        self.state_changed.connect(self.handle_state_change)
        self.reply_requested.connect(self.show_reply_docked)
        self.reply_streamed.connect(self.stream_reply_docked)
        self.reply_dismissed.connect(self.reply_atlas.dismiss)
        self.cursor_hide_req.connect(self.hide_cursor_now)
        self.cursor_restore_req.connect(self.restore_cursor_now)
        self.passthrough_req.connect(self.set_passthrough)
        self.drop_fly_req.connect(self.drop_overlay.fly_to)
        self.drop_hide_req.connect(self.drop_overlay.fly_home)

        self._anim = QTimer(self)
        self._anim.timeout.connect(self.advance_animation)
        self._anim.start(16)

        self.warm_gui = WarmGuiRunner(on_pointer=self.request_drop_fly)
        self.warm_gui.warm_up_async()
        threading.Thread(target=get_wake_spotter, daemon=True).start()

        self.mic = ContinuousMic(on_speech_pause=self.warm_gui.trigger_prescan)
        self.mic.start()
        self.session = AgentSession(
            mic=self.mic,
            runner=self.warm_gui,
            on_state=lambda st, msg: self.state_changed.emit(st, msg),
            on_reply=lambda txt: self.reply_requested.emit(txt),
            on_reply_stream=lambda txt: self.reply_streamed.emit(txt),
            on_dismiss=lambda: self.reply_dismissed.emit(),
            on_cursor_hide=lambda: self.cursor_hide_req.emit(),
            on_cursor_restore=lambda: self.cursor_restore_req.emit(),
            on_passthrough=self.request_passthrough,
            on_drop_hide=self.request_drop_hide,
        )
        self.session.start()

    def showEvent(self, event) -> None:
        exclude_from_capture(int(self.winId()))
        super().showEvent(event)

    def show_reply_docked(self, text: str) -> None:
        self.reply_atlas.show_reply(text)
        self.raise_()

    def stream_reply_docked(self, text: str) -> None:
        self.reply_atlas.stream_reply(text)
        self.raise_()

    def hide_cursor_now(self) -> None:
        self.cursor_guard.hide_and_save()

    def restore_cursor_now(self) -> None:
        if self.drop_overlay.isVisible() and self.drop_overlay.returning_home:
            return
        self.drop_overlay.hide_immediately()
        self.cursor_guard.restore()

    def request_passthrough(self, enabled: bool) -> None:
        if not self._passthrough:
            self._pt_event.clear()
            self.passthrough_req.emit(enabled)
            self._pt_event.wait(0.05)

    def set_passthrough(self, enabled: bool) -> None:
        self._passthrough = enabled
        set_click_through(int(self.winId()), enabled)
        self._pt_event.set()

    def request_drop_fly(self, x: float, y: float, instant: bool = False) -> None:
        self.cursor_guard.hide_and_save()
        self.drop_fly_req.emit(x, y, instant)

    def request_drop_hide(self) -> None:
        self.drop_hide_req.emit()

    def handle_state_change(self, st: str, payload: str) -> None:
        self.state = st
        if st in ("acting", "listening_acting"):
            self.set_passthrough(True)
        elif st in ("idle", "listening", "listening_working"):
            self.set_passthrough(False)
        if st == "error":
            self._error_until = time.monotonic() + 1.8
        if payload:
            self.setToolTip(payload)

    def advance_animation(self) -> None:
        now = time.monotonic()
        dt = max(0.001, now - self._last_t)
        self._last_t = now

        is_listening = self.state in ("listening", "listening_working", "listening_acting")
        is_working = self.state in ("thinking", "acting", "listening_working", "listening_acting")
        in_error = now < self._error_until or self.state == "error"

        la, ba = self._line_alpha.value, self._bars_alpha.value
        if is_listening:
            self._atlas_w.target = 172.0
            self._line_alpha.target = 0.0
            self._bars_alpha.target = 1.0 if la < 0.08 else 0.0
        else:
            self._atlas_w.target = 112.0
            self._bars_alpha.target = 0.0
            self._line_alpha.target = 1.0 if ba < 0.08 else 0.0

        if in_error:
            self._glow_alpha.target = 1.0
            self._error_mix.target = 1.0
        elif is_working:
            self._glow_alpha.target = 1.0
            self._error_mix.target = 0.0
        else:
            self._glow_alpha.target = 0.0
            self._error_mix.target = 0.0

        self._atlas_w.step(dt)
        self._line_alpha.step(dt)
        self._bars_alpha.step(dt)
        self._glow_alpha.step(dt)
        self._error_mix.step(dt)

        ga = max(0.0, min(1.0, self._glow_alpha.value))
        em = max(0.0, min(1.0, self._error_mix.value))
        glow_rgb: tuple[int, int, int] | None = None
        if ga > 0.02:
            pulse = 0.88 + 0.12 * math.sin(now * 3.2)
            r = int(round(45 * (1.0 - em) + 255 * em))
            g = int(round(158 * (1.0 - em) + 72 * em))
            b = int(round(255 * (1.0 - em) + 96 * em))
            glow_rgb = (r, g, b)
            self.surface.shadow.setOffset(0.0, 0.0)
            self.surface.shadow.setBlurRadius(12.0 + 4.0 * ga)
            self.surface.shadow.setColor(QColor(r, g, b, int(135 * ga * pulse)))
        else:
            self.surface.shadow.setOffset(0.0, 3.0)
            self.surface.shadow.setBlurRadius(16.0)
            self.surface.shadow.setColor(QColor(12, 24, 48, 58))

        self.reply_atlas.advance_animation()
        self.surface.shadow.setEnabled(not self.reply_atlas.is_absorbing())
        self.reply_atlas.sync_top_atlas(self._atlas_w.value, glow_rgb, ga * (0.88 + 0.12 * math.sin(now * 3.2)) if glow_rgb else 0.0)

        lvl = self.mic.live_level if is_listening else 0.0
        mid = (self.BAR_COUNT - 1) / 2.0
        for i, sp in enumerate(self._bar_heights):
            dist = abs(i - mid) / mid
            env = (1.0 - 0.72 * (dist ** 1.35)) * (0.68 + 0.32 * abs(math.sin(i * 0.85)))
            wave_mod = 0.62 + 0.38 * math.sin(now * 13.5 + i * 0.85)
            base_idle = 3.0 + 1.4 * math.sin(now * 5.0 + i * 0.65)
            sp.target = min(22.0, base_idle + lvl * 17.0 * env * wave_mod)
            sp.step(dt)

        self.surface.update()

    def paint_atlas_surface(self, widget: QWidget) -> None:
        p = QPainter(widget)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        now = time.monotonic()

        pw = max(84.0, self._atlas_w.value)
        ph = self.ATLAS_H
        px = (self.CANVAS_W - pw) / 2.0
        py = (self.CANVAS_H - ph) / 2.0
        cx = self.CANVAS_W / 2.0
        cy = self.CANVAS_H / 2.0

        atlas_rect = QRectF(px, py, pw, ph)
        radius = ph / 2.0

        ga = max(0.0, min(1.0, self._glow_alpha.value))
        em = max(0.0, min(1.0, self._error_mix.value))
        glow_r = int(round(45 * (1.0 - em) + 255 * em))
        glow_g = int(round(158 * (1.0 - em) + 72 * em))
        glow_b = int(round(255 * (1.0 - em) + 96 * em))

        p.setPen(Qt.PenStyle.NoPen)

        # When a reply atlas is absorbing into the top Atlas, ReplyAtlas renders the unified container.
        if not self.reply_atlas.is_absorbing():
            # Translucent frosted white-ice glass (Skydive Frost style).
            glass = QLinearGradient(px, py, px, py + ph)
            glass.setColorAt(0.0, QColor(255, 255, 255, 218))
            glass.setColorAt(0.55, QColor(242, 248, 255, 202))
            glass.setColorAt(1.0, QColor(226, 238, 255, 196))
            p.setBrush(QBrush(glass))
            p.drawRoundedRect(atlas_rect, radius, radius)

            clip = QPainterPath()
            clip.addRoundedRect(atlas_rect, radius, radius)
            p.setClipPath(clip)

            # Subtle inner status tint when active/error.
            if ga > 0.01:
                p.setBrush(QColor(glow_r, glow_g, glow_b, int(22 * ga)))
                p.drawRoundedRect(atlas_rect, radius, radius)

            # Soft upper glass sheen + inner optical bevel.
            sheen = QLinearGradient(px, py, px, py + ph * 0.48)
            sheen.setColorAt(0.0, QColor(255, 255, 255, 120))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setBrush(QBrush(sheen))
            p.drawRoundedRect(QRectF(px + 2.0, py + 1.0, pw - 4.0, ph * 0.46), radius, radius)

        la = max(0.0, min(1.0, self._line_alpha.value))
        if la > 0.02:
            line_w = 54.0
            line_h = 3.6
            lx = cx - line_w / 2.0
            ly = cy - line_h / 2.0
            shift = 0.5 + 0.34 * math.sin(now * 2.0)
            grad = QLinearGradient(lx, cy, lx + line_w, cy)
            grad.setColorAt(0.0, QColor(33, 118, 255, int(235 * la)))
            grad.setColorAt(max(0.05, shift - 0.18), QColor(72, 168, 255, int(245 * la)))
            grad.setColorAt(shift, QColor(125, 206, 255, int(255 * la)))
            grad.setColorAt(min(0.95, shift + 0.18), QColor(72, 168, 255, int(245 * la)))
            grad.setColorAt(1.0, QColor(33, 118, 255, int(235 * la)))
            p.setBrush(QBrush(grad))
            p.drawRoundedRect(QRectF(lx, ly, line_w, line_h), line_h / 2.0, line_h / 2.0)

        ba = max(0.0, min(1.0, self._bars_alpha.value))
        if ba > 0.02:
            spacing = 6.2
            bar_w = 2.6
            start_x = cx - ((self.BAR_COUNT - 1) * spacing) / 2.0
            for i, sp in enumerate(self._bar_heights):
                bx = start_x + i * spacing
                h = sp.value
                bar_grad = QLinearGradient(bx, cy - h / 2.0, bx, cy + h / 2.0)
                bar_grad.setColorAt(0.0, QColor(92, 182, 255, int(250 * ba)))
                bar_grad.setColorAt(1.0, QColor(30, 116, 245, int(250 * ba)))
                p.setBrush(QBrush(bar_grad))
                p.drawRoundedRect(QRectF(bx - bar_w / 2.0, cy - h / 2.0, bar_w, h), bar_w / 2.0, bar_w / 2.0)

        if not self.reply_atlas.is_absorbing():
            # Defined inner bevel + outer crisp glass edge.
            p.setClipping(False)
            inner_rim = QLinearGradient(px, py, px, py + ph)
            inner_rim.setColorAt(0.0, QColor(255, 255, 255, 165))
            inner_rim.setColorAt(1.0, QColor(255, 255, 255, 35))
            p.setPen(QPen(QBrush(inner_rim), 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(atlas_rect.adjusted(1.6, 1.6, -1.6, -1.6), radius - 1.6, radius - 1.6)

            rim = QLinearGradient(px, py, px, py + ph)
            if ga > 0.05:
                rim.setColorAt(0.0, QColor(255, 255, 255, 245))
                rim.setColorAt(1.0, QColor(glow_r, glow_g, glow_b, int(150 * ga + 70)))
            else:
                rim.setColorAt(0.0, QColor(255, 255, 255, 245))
                rim.setColorAt(0.5, QColor(170, 195, 225, 155))
                rim.setColorAt(1.0, QColor(135, 165, 205, 170))
            p.setPen(QPen(QBrush(rim), 1.2))
            p.drawRoundedRect(atlas_rect.adjusted(0.6, 0.6, -0.6, -0.6), radius - 0.6, radius - 0.6)

        p.end()

    def mousePressEvent(self, event) -> None:
        if self._passthrough:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if self.session.busy:
                self.cancel_immediately()
            else:
                self.session.trigger_push_to_talk()
        elif event.button() == Qt.MouseButton.RightButton:
            self.show_menu(event.globalPosition().toPoint())

    def cancel_immediately(self) -> None:
        self.session.cancel()
        self.drop_overlay.hide_immediately()
        self.cursor_guard.restore()
        self.reply_dismissed.emit()
        self.state_changed.emit("idle", "Ready")

    def show_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        act_wake = menu.addAction(f"Wake word: {'ON' if self.session.wake_enabled else 'OFF'}")
        menu.addSeparator()
        act_quit = menu.addAction("Quit")
        chosen = menu.exec(pos)
        if chosen == act_wake:
            self.session.wake_enabled = not self.session.wake_enabled
        elif chosen == act_quit:
            self.quit_app()

    def quit_app(self) -> None:
        self.cancel_immediately()
        self.mic.stop()
        self.reply_atlas.close()
        self.drop_overlay.close()
        QApplication.quit()


def main() -> None:
    def log_qt_exception(exc_type, exc_val, exc_tb) -> None:
        msg = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        log_flow("qt_exc", msg.strip()[-400:])

    sys.excepthook = log_qt_exception
    replace_previous_instance(ROOT / ".logs" / "atlas.pids")
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    atlas = DynamicAtlas()
    atlas.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
