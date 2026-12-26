"""Lean Windows agent execution loop for Atlas."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable

from ..core.clock import KillSwitch, SessionClock
from ..core.shell import run_powershell
from ..core.types import Frame
from ..core.win32 import foreground_window, foreground_window_handle
from ..input.executor import Executor
from ..providers.base import Message, Provider, ProviderError
from ..screen.ring import FrameRing
from ..screen.uia import UiaMap, scan_uia_map
from .commands import Command, LineParser, MUTATING_VERBS, POINTER_VERBS


@dataclass
class BrainConfig:
    max_turns: int = 50
    max_seconds: float = 600.0
    max_tokens: int = 0
    app_response_timeout_s: float = 0.75
    coordinate_space: str = "norm1000"


@dataclass
class LiveSpeechChannel:
    """Thread-safe live transcript state shared between speech streaming and Brain."""

    text: str = ""
    final: bool = False
    _event: asyncio.Event = field(default_factory=asyncio.Event)

    def update(self, text: str, *, final: bool = False) -> None:
        if text:
            self.text = text
        if final:
            self.final = True
        self._event.set()

    async def wait_change(self, timeout_s: float) -> bool:
        if self.final:
            return True
        self._event.clear()
        if self.final:
            return True
        try:
            await asyncio.wait_for(self._event.wait(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            return False
@dataclass
class RunResult:
    status: str  # "done" | "asked" | "stopped" | "max_turns" | "error"
    summary: str = ""
    error: str = ""
    turns: int = 0
    commands: int = 0


class Brain:
    """Streams commands from the active AI provider and executes them on Windows."""

    def __init__(
        self,
        *,
        provider: Provider,
        ring: FrameRing,
        executor: Executor,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        printer: Callable[[str], None] | None = None,
        cursor: Callable[[], tuple[int, int] | None] | None = None,
        config: BrainConfig | None = None,
        live_speech: LiveSpeechChannel | None = None,
    ) -> None:
        self.provider = provider
        self.ring = ring
        self.executor = executor
        self.clock = clock
        self.killswitch = killswitch or executor.killswitch
        self.print = printer or (lambda _s: None)
        self.cursor = cursor
        self.cfg = config or BrainConfig()
        self.live_speech = live_speech
        self.has_mutated = False
        self._norm1000 = self.cfg.coordinate_space == "norm1000"

    def to_pixels(self, x: float, y: float, frame: Frame) -> tuple[float, float]:
        if self._norm1000:
            return x * frame.width / 1000.0, y * frame.height / 1000.0
        return x, y

    def from_pixels(self, x: float, y: float, frame: Frame) -> tuple[int, int]:
        if self._norm1000:
            return int(round(x * 1000.0 / max(1, frame.width))), int(round(y * 1000.0 / max(1, frame.height)))
        return int(round(x)), int(round(y))

    def scale_command_to_pixels(self, cmd: Command, frame: Frame) -> Command:
        if cmd.verb not in POINTER_VERBS:
            return cmd
        args = dict(cmd.args)
        if "x" in args and "y" in args:
            args["x"], args["y"] = self.to_pixels(args["x"], args["y"], frame)
        if "x1" in args and "y1" in args and "x2" in args and "y2" in args:
            args["x1"], args["y1"] = self.to_pixels(args["x1"], args["y1"], frame)
            args["x2"], args["y2"] = self.to_pixels(args["x2"], args["y2"], frame)
        return Command(verb=cmd.verb, args=args, as_written=cmd.as_written)

    def build_turn_prompt(
        self,
        task: str,
        frame: Frame,
        turn: int,
        last_cmds: list[str],
        feedback: list[str],
        *,
        live_text: str = "",
        still_speaking: bool = False,
    ) -> str:
        lines: list[str] = []
        if live_text:
            if still_speaking:
                lines.append(
                    f"User (STILL SPEAKING, partial so far): {live_text}\n"
                    "Act now on any clear step you can already perform (e.g. opening/focusing an app or navigating). "
                    "If the phrase is still incomplete or ambiguous, output 'wait 250'. "
                    "Do NOT emit 'done' or 'say' until the user finishes speaking."
                )
            else:
                lines.append(f"User said: {live_text}")
        if turn == 1:
            lines.append(f"Task: {task}")
        else:
            if last_cmds:
                lines.append("Executed: " + "; ".join(last_cmds))
            if feedback:
                lines.extend(feedback)
        win = foreground_window()
        if win[0] or win[1]:
            lines.append(f"Active window: {win}")
        if self.cursor:
            pos = self.cursor()
            if pos:
                gx, gy = self.from_pixels(pos[0], pos[1], frame)
                lines.append(f"Cursor: ({gx}, {gy})")
        return "\n".join(lines)

    async def wait_post_action_settle(
        self,
        frame: Frame,
        last_dispatch_t: float,
        prev_fg_hwnd: int,
        *,
        wait_budget_s: float | None = None,
    ) -> UiaMap | None:
        """Wait up to wait_budget_s (750ms default, 1.5s for app launches) or return early when new app UIA loads."""
        base = self.cfg.app_response_timeout_s if wait_budget_s is None else wait_budget_s
        budget_s = min(1.5, max(0.05, base))
        deadline = time.monotonic() + budget_s
        wait_after_t = last_dispatch_t
        await self.ring.wait_change_after(wait_after_t, min(0.15, budget_s))
        latest_uia: UiaMap | None = None
        while time.monotonic() < deadline and not self.killswitch.stopped:
            uia = await asyncio.to_thread(scan_uia_map, frame.width, frame.height)
            latest_uia = uia
            if uia.fg_hwnd and uia.fg_hwnd != prev_fg_hwnd and uia.fg_count > 0:
                return uia
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            newest = self.ring.newest()
            wait_after_t = newest.t if newest is not None else self.clock.now()
            await self.ring.wait_change_after(wait_after_t, min(0.15, remaining))
        return latest_uia

    async def run(self, task: str) -> RunResult:
        start = self.clock.now()
        first = await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult("error", error="no frames captured")

        total_cmds = 0
        last_cmds: list[str] = []
        feedback: list[str] = []
        announced_final = False

        for turn in range(1, self.cfg.max_turns + 1):
            if self.killswitch.stopped:
                return RunResult("stopped", summary="Stopped.", turns=turn - 1, commands=total_cmds)
            if (self.clock.now() - start) >= self.cfg.max_seconds:
                return RunResult("stopped", summary="Timed out.", turns=turn - 1, commands=total_cmds)

            frame = self.ring.newest() or first
            prev_fg_hwnd = foreground_window_handle()
            self.print(f"turn {turn}/{self.cfg.max_turns}")
            live_text = ""
            still_speaking = False
            if self.live_speech is not None:
                still_speaking = not self.live_speech.final
                if still_speaking or not announced_final:
                    live_text = self.live_speech.text
                    if not still_speaking:
                        announced_final = True
            prompt_text = self.build_turn_prompt(
                task,
                frame,
                turn,
                last_cmds,
                feedback,
                live_text=live_text,
                still_speaking=still_speaking,
            )
            last_cmds = []
            feedback = []

            parser = LineParser()
            turn_done: RunResult | None = None
            turn_error = False
            mutated = False
            launched_app = False
            last_dispatch_t: float | None = None

            async def execute_command(cmd: Command) -> None:
                nonlocal total_cmds, turn_done, turn_error, mutated, launched_app, last_dispatch_t
                if self.killswitch.stopped or turn_done is not None:
                    return
                total_cmds += 1
                self.print(f"cmd: {cmd.as_written}")

                if cmd.verb == "done":
                    if self.live_speech is not None and not self.live_speech.final:
                        feedback.append("User is still speaking; wait for the rest of their request before finishing.")
                        return
                    if turn_error:
                        feedback.append("Previous command in this turn failed; resolve it or use NEED_VISION before emitting done.")
                        return
                    turn_done = RunResult("done", summary=cmd.args.get("text", ""), turns=turn, commands=total_cmds)
                    return
                if cmd.verb == "exit":
                    if self.live_speech is not None and not self.live_speech.final:
                        feedback.append("User is still speaking; wait for the rest of their request before exiting.")
                        return
                    turn_done = RunResult("exit", summary="", turns=turn, commands=total_cmds)
                    return
                if cmd.verb == "say":
                    if self.live_speech is not None and not self.live_speech.final:
                        feedback.append("User is still speaking; wait for the rest of their request before replying.")
                        return
                    turn_done = RunResult("asked", summary=cmd.args.get("text", ""), turns=turn, commands=total_cmds)
                    return
                if cmd.verb == "wait":
                    delay_s = cmd.args["ms"] / 1000.0
                    if self.live_speech is not None and not self.live_speech.final:
                        await self.live_speech.wait_change(max(delay_s, 1.5))
                    else:
                        await asyncio.sleep(delay_s)
                    last_cmds.append(cmd.as_written)
                    return
                if cmd.verb == "shell":
                    ok, out = await asyncio.to_thread(run_powershell, cmd.args["text"])
                    last_cmds.append(cmd.as_written)
                    if not ok:
                        turn_error = True
                    else:
                        launched_app = True
                    if out:
                        feedback.append(f"Shell output ({'ok' if ok else 'err'}): {out}")
                    elif not ok:
                        feedback.append("Shell output (err): command failed")
                    mutated = True
                    self.has_mutated = True
                    last_dispatch_t = self.clock.now()
                    return

                px_cmd = self.scale_command_to_pixels(cmd, frame)
                res = await self.executor.execute(px_cmd, frame)
                last_cmds.append(cmd.as_written)
                if res.error:
                    turn_error = True
                    feedback.append(f"{cmd.as_written} failed: {res.error}")
                if cmd.verb == "press" and "cmd" in cmd.args.get("keys", []):
                    launched_app = True
                if cmd.verb in MUTATING_VERBS:
                    mutated = True
                    self.has_mutated = True
                    last_dispatch_t = res.posted_t or self.clock.now()

            aborted_stale = False
            stream_buf = ""
            last_streamed = ""
            try:
                async for chunk in self.provider.stream(
                    [Message(role="user", content=prompt_text)],
                    images=[frame],
                    max_tokens=self.cfg.max_tokens,
                ):
                    if self.killswitch.stopped:
                        break
                    if still_speaking and self.live_speech is not None and self.live_speech.final and not mutated and not last_cmds:
                        aborted_stale = True
                        break
                    if not still_speaking:
                        stream_buf += chunk
                        if "\n" in stream_buf:
                            stream_buf = stream_buf.rsplit("\n", 1)[-1]
                        stripped = stream_buf.lstrip()
                        for prefix in ("done ", "say "):
                            if stripped.startswith(prefix):
                                partial = stripped[len(prefix):].strip().strip('"')
                                if len(partial) > len(last_streamed):
                                    last_streamed = partial
                                    self.print(f"stream_reply: {partial}")
                                break
                    for cmd in parser.feed(chunk):
                        await execute_command(cmd)
                        if turn_done is not None:
                            break
                    if turn_done is not None:
                        break
                if aborted_stale:
                    continue
                if turn_done is None and not self.killswitch.stopped:
                    for cmd in parser.flush():
                        await execute_command(cmd)
                        if turn_done is not None:
                            break
            except ProviderError as exc:
                self.print(f"provider error: {exc}")
                return RunResult("error", error=str(exc), turns=turn, commands=total_cmds)
            except Exception as exc:
                self.print(f"result: error: {exc}")
                return RunResult("error", error=str(exc), turns=turn, commands=total_cmds)

            if turn_done is not None:
                return turn_done
            if not last_cmds:
                if self.live_speech is not None and not self.live_speech.final:
                    await self.live_speech.wait_change(0.35)
                    continue
                return RunResult("done", summary="Didn't catch that.", turns=turn, commands=total_cmds)

            # Wait up to 1.5s for app launches (750ms for normal UI actions), returning early when new app UIA loads.
            if mutated and last_dispatch_t is not None:
                budget = 1.5 if launched_app else self.cfg.app_response_timeout_s
                next_uia = await self.wait_post_action_settle(frame, last_dispatch_t, prev_fg_hwnd, wait_budget_s=budget)
                if next_uia is not None and hasattr(self.provider, "set_next_uia"):
                    self.provider.set_next_uia(next_uia)

        return RunResult("max_turns", summary="Reached max turns.", turns=self.cfg.max_turns, commands=total_cmds)
