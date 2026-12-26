"""Persistent warm in-process GUI runner for Atlas.

Keeps capture backend, input injector, AI provider, and an asyncio loop warm
in memory so runs start in ~20-40ms instead of spawning a cold subprocess.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable

from ..core.clock import KillSwitch, SessionClock
from ..core.config import Config
from ..core.env import active_gemini_model
from ..core.logger import log_flow
from ..input.executor import Executor
from ..input.inject import make_input_backend
from ..providers.registry import create_provider
from ..screen.backend import make_backend
from ..screen.capture import Capturer
from ..screen.display import cursor_position, pick_display
from ..screen.gate import ChangeGate
from ..screen.ring import FrameRing
from ..screen.uia import UiaMap, scan_uia_map
from .loop import Brain, BrainConfig, LiveSpeechChannel

_DANGLING_TAIL = frozenset({
    "a", "an", "and", "are", "at", "for", "from", "her", "his", "in", "is",
    "it", "me", "my", "of", "on", "or", "some", "that", "the", "their", "this",
    "to", "uh", "um", "with", "your",
})


def should_start_live_brain(partial_text: str) -> bool:
    """Return True when live partial speech has >= 2 meaningful words and isn't mid-phrase."""
    words = partial_text.strip().split()
    if len(words) < 2:
        return False
    if len(words) >= 5:
        return True
    tail = words[-1].lower().strip(".,!?;:\"'")
    return bool(tail) and tail not in _DANGLING_TAIL


class WarmGuiRunner:
    """In-process warm runner eliminating subprocess cold-start latency."""

    def __init__(
        self,
        model: str | None = None,
        on_pointer: Callable[..., None] | None = None,
    ) -> None:
        self._model = model or active_gemini_model()
        self._on_pointer = on_pointer
        self._ready = threading.Event()
        self._init_error: str | None = None
        self._killswitch: KillSwitch | None = None

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.run_event_loop, name="atlas-warm-gui", daemon=True)
        self._thread.start()

        self._cfg: Config | None = None
        self._provider = None
        self._display = None
        self._cap_backend = None
        self._exec_backend = None
        self._prescan: tuple[float, object, UiaMap] | None = None
        self._prescan_task: asyncio.Task | None = None
        self._live_channel: LiveSpeechChannel | None = None
        self._live_task: asyncio.Task | None = None
        self._live_brain: Brain | None = None
        self._live_task_text: str = ""
        self._live_on_line: Callable[[str], None] | None = None

    def run_event_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def warm_up_async(self) -> None:
        self._loop.call_soon_threadsafe(self.initialize_warm)

    def initialize_warm(self) -> None:
        if self._ready.is_set():
            return
        t0 = time.monotonic()
        try:
            cfg = Config(model=self._model)
            self._cfg = cfg
            self._provider = create_provider(cfg.model)
            self._display = pick_display(cfg.display)
            self._cap_backend = make_backend()
            self._exec_backend = make_input_backend(on_pointer=self._on_pointer)
            self._loop.create_task(self._provider.warm())
            log_flow(
                "warm_init",
                f"ready model={cfg.model} fps={cfg.fps} timeout={cfg.app_response_timeout_s}",
                elapsed_ms=(time.monotonic() - t0) * 1000,
            )
        except Exception as exc:
            self._init_error = str(exc)
            log_flow("warm_init_err", str(exc))
        finally:
            self._ready.set()

    def trigger_prescan(self) -> None:
        """Schedule non-blocking Frame #1 + UIA pre-scan when speech pauses."""
        if self._ready.is_set() and self._init_error is None:
            self._loop.call_soon_threadsafe(self.schedule_prescan)

    def schedule_prescan(self) -> None:
        if self._prescan_task is not None and not self._prescan_task.done():
            return
        if self._prescan is not None and (time.monotonic() - self._prescan[0]) < 0.25:
            return
        self._prescan_task = self._loop.create_task(self.run_prescan())

    async def run_prescan(self) -> None:
        if self._cap_backend is None or self._display is None:
            return
        t0 = time.monotonic()
        try:
            sw, sh = int(self._display.width_pt), int(self._display.height_pt)
            img, uia_map = await asyncio.gather(
                asyncio.to_thread(self._cap_backend.grab, self._display),
                asyncio.to_thread(scan_uia_map, sw, sh),
            )
            self._prescan = (time.monotonic(), img, uia_map)
            log_flow("prescan", f"uia={uia_map.count}", elapsed_ms=(time.monotonic() - t0) * 1000)
        except Exception:
            self._prescan = None

    def cancel(self) -> None:
        self._prescan = None
        self._live_channel = None
        if self._live_task is not None and not self._live_task.done():
            self._loop.call_soon_threadsafe(self._live_task.cancel)
        ks = self._killswitch
        if ks is not None:
            ks.trigger("cancelled by user")

    def uses_live_audio(self) -> bool:
        if not self._ready.is_set() or self._provider is None:
            return False
        return bool(getattr(self._provider, "uses_live_audio", False))

    def handle_live_partial(self, partial: str) -> None:
        """Update live transcript and start the full Brain agent loop while user is still speaking."""
        ch = self._live_channel
        if ch is None:
            return
        ch.update(partial, final=False)
        if self._live_task is None and should_start_live_brain(partial):
            log_flow("live_brain_start", f"partial={partial[:80]!r}")
            self._live_task = self._loop.create_task(
                self.execute_task_async(self._live_task_text, self._live_on_line, live_speech=ch)
            )

    def start_live_session(
        self,
        live_pcm,
        task_text: str,
        on_line: Callable[[str], None] | None = None,
    ) -> None:
        """Start streaming live PCM and arm the live Brain controller."""
        if not self._ready.is_set():
            self.warm_up_async()
            self._ready.wait()
        self._prescan = None
        self._live_task_text = task_text
        self._live_on_line = on_line
        self._live_channel = LiveSpeechChannel()
        if self._live_task is not None and not self._live_task.done():
            self._loop.call_soon_threadsafe(self._live_task.cancel)
        self._live_task = None
        if self._provider is not None and getattr(self._provider, "uses_live_audio", False):
            self._loop.call_soon_threadsafe(
                lambda: self._provider.start_live_listen(live_pcm, on_partial=self.handle_live_partial)
            )

    def abort_live_session(self) -> None:
        """Abort an active live session when listening times out or cancels."""
        if not self._ready.is_set() or self._provider is None:
            return
        self._live_channel = None
        if getattr(self._provider, "uses_live_audio", False):
            self._loop.call_soon_threadsafe(lambda: self._provider.stop_live_listen(had_speech=False))
        if self._live_task is not None and not self._live_task.done():
            self._loop.call_soon_threadsafe(self._live_task.cancel)
        self._live_task = None

    def finish_live_speech(self, audio_wav: bytes) -> tuple[str, str]:
        """Finalize live speech transcript, wake/start Brain if needed, and await completion."""
        if not self._ready.is_set():
            self.warm_up_async()
        self._ready.wait()
        if self._init_error:
            return ("error", self._init_error)
        fut = asyncio.run_coroutine_threadsafe(self.finish_live_speech_async(audio_wav), self._loop)
        try:
            return fut.result()
        except Exception as exc:
            log_flow("warm_gui_err", str(exc))
            return ("error", str(exc))

    async def finish_live_speech_async(self, audio_wav: bytes) -> tuple[str, str]:
        assert self._provider is not None
        transcript = ""
        if getattr(self._provider, "uses_live_audio", False):
            self._provider.stop_live_listen(had_speech=True)
            transcript = await self._provider.finish_live_transcript()

        ch = self._live_channel
        if ch is not None:
            ch.update(transcript, final=True)

        if not transcript and getattr(self._provider, "uses_live_audio", False):
            if self._live_task is not None and not self._live_task.done():
                self._live_task.cancel()
            self._live_task = None
            self._live_channel = None
            return ("done", "I didn't hear you.")

        already_mutated = (
            self._live_task is not None
            and not self._live_task.done()
            and self._live_brain is not None
            and self._live_brain.has_mutated
        )
        if transcript and not already_mutated and hasattr(self._provider, "classify_route"):
            route = await self._provider.classify_route(transcript)
            if route == "exit":
                if self._live_task is not None and not self._live_task.done():
                    self._live_task.cancel()
                self._live_task = None
                self._live_channel = None
                return ("exit", "")
            if route == "conversation":
                if self._live_task is not None and not self._live_task.done():
                    self._live_task.cancel()
                self._live_task = None
                self._live_channel = None
                full_text = ""
                try:
                    async for chunk in self._provider.stream_conversation(transcript):
                        full_text += chunk
                        if self._live_on_line is not None and full_text.strip():
                            self._live_on_line(f"stream_reply: {full_text}")
                    return ("done", full_text.strip())
                except Exception as exc:
                    log_flow("warm_conversation_err", str(exc))
                    return ("error", str(exc))

        if self._live_task is not None and not self._live_task.done():
            if self._live_brain is None or not self._live_brain.has_mutated:
                self._live_task.cancel()
                self._live_task = None

        if self._live_task is None:
            self._live_task = self._loop.create_task(
                self.execute_task_async(
                    self._live_task_text,
                    self._live_on_line,
                    audio_wav=(None if transcript else audio_wav),
                    live_speech=(ch if transcript else None),
                )
            )
        task = self._live_task
        try:
            status, summary = await task
            if transcript and status == "done" and summary and hasattr(self._provider, "record_conversation_turn"):
                self._provider.record_conversation_turn(transcript, summary)
            return (status, summary)
        finally:
            if self._live_task is task:
                self._live_task = None
            self._live_channel = None

    def reset_conversation(self) -> None:
        """Clear Gemini conversation history and keep the Live WebSocket warm for the next command."""
        self._prescan = None
        if not self._ready.is_set() or self._provider is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(self._provider.aclose(), self._loop)
            fut.result(timeout=2.0)
        except Exception:
            pass

    def run_task(
        self,
        task_text: str,
        on_line: Callable[[str], None] | None = None,
        audio_wav: bytes | None = None,
    ) -> tuple[str, str]:
        """Execute a task synchronously on the warm asyncio loop. Returns (status, summary)."""
        if not self._ready.is_set():
            self.warm_up_async()
        self._ready.wait()
        if self._init_error:
            return ("error", self._init_error)

        fut = asyncio.run_coroutine_threadsafe(self.execute_task_async(task_text, on_line, audio_wav), self._loop)
        try:
            return fut.result()
        except Exception as exc:
            log_flow("warm_gui_err", str(exc))
            return ("error", str(exc))

    async def execute_task_async(
        self,
        task_text: str,
        on_line: Callable[[str], None] | None,
        audio_wav: bytes | None = None,
        live_speech: LiveSpeechChannel | None = None,
    ) -> tuple[str, str]:
        assert self._cfg is not None and self._provider is not None
        assert self._display is not None and self._cap_backend is not None and self._exec_backend is not None

        t0 = time.monotonic()
        clock = SessionClock()
        killswitch = KillSwitch()
        self._killswitch = killswitch

        ring = FrameRing(self._cfg.ring_size)
        executor = Executor(self._exec_backend, clock, killswitch)
        capturer = Capturer(
            self._cap_backend,
            self._display,
            clock,
            ring,
            fps=self._cfg.fps,
            gate=ChangeGate(self._cfg.change_threshold, self._cfg.heartbeat_s),
        )

        # Wait briefly if a post-speech prescan is finishing, otherwise capture Frame #1 fresh.
        if self._prescan_task is not None and not self._prescan_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._prescan_task), timeout=0.4)
            except Exception:
                pass
        prescan = self._prescan
        self._prescan = None
        if prescan is not None and (time.monotonic() - prescan[0]) <= 1.2:
            capturer.push_image(prescan[1])
            self._provider.set_next_uia(prescan[2])
            log_flow("warm_frame1", "prescanned", elapsed_ms=(time.monotonic() - t0) * 1000)
        else:
            try:
                capturer.capture_once()
            except Exception:
                pass
            log_flow("warm_frame1", "captured", elapsed_ms=(time.monotonic() - t0) * 1000)
        capturer.start()

        def emit_line(msg: str) -> None:
            if on_line:
                try:
                    on_line(msg)
                except Exception:
                    pass

        brain = Brain(
            provider=self._provider,
            ring=ring,
            executor=executor,
            clock=clock,
            killswitch=killswitch,
            printer=emit_line,
            cursor=cursor_position,
            config=BrainConfig(
                max_turns=self._cfg.max_turns,
                max_seconds=self._cfg.max_seconds,
                max_tokens=self._cfg.max_tokens,
                app_response_timeout_s=self._cfg.app_response_timeout_s,
                coordinate_space=self._cfg.coordinate_space,
            ),
            live_speech=live_speech,
        )

        try:
            self._live_brain = brain
            self._provider.set_next_audio(audio_wav)
            result = await brain.run(task_text)
            log_flow(
                "warm_gui_done",
                f"status={result.status} turns={result.turns} cmds={result.commands}",
                elapsed_ms=(time.monotonic() - t0) * 1000,
            )
            return (result.status, result.summary or result.error or "")
        finally:
            if self._live_brain is brain:
                self._live_brain = None
            self._killswitch = None
            capturer.stop()
            self._exec_backend.reset_pointer()
            try:
                self._provider.end_task()
            except Exception:
                pass
