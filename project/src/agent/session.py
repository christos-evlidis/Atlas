"""Voice wake, listening, and conversation lifecycle coordinator."""

from __future__ import annotations

import queue
import re
import threading
import time
from typing import Callable

from ..core.logger import log_flow
from ..core.mic import ContinuousMic
from ..core.wake import StreamingWakeDetector
from .runner import WarmGuiRunner

_CMD_RE = re.compile(r"^cmd:\s+(.*)")
_TURN_RE = re.compile(r"^turn\s+(\d+)/")
_COORD_RE = re.compile(r"^(move|click|double|drag|scroll|hold|release)\b")
_FORBIDDEN_REPLY_CHARS_RE = re.compile(r"[-_—–]+")


def clean_reply_text(text: str) -> str:
    """Ensure spoken/displayed Atlas replies never contain hyphens, dashes, or underscores."""
    return " ".join(_FORBIDDEN_REPLY_CHARS_RE.sub(" ", text).split())


class AgentSession:
    """Coordinates wake detection, active listening, live agent execution, and follow-ups."""

    def __init__(
        self,
        *,
        mic: ContinuousMic,
        runner: WarmGuiRunner,
        on_state: Callable[[str, str], None],
        on_reply: Callable[[str], None],
        on_dismiss: Callable[[], None],
        on_cursor_hide: Callable[[], None],
        on_cursor_restore: Callable[[], None],
        on_passthrough: Callable[[bool], None],
        on_drop_hide: Callable[[], None],
        on_reply_stream: Callable[[str], None] | None = None,
    ) -> None:
        self.mic = mic
        self.runner = runner
        self._on_state = on_state
        self._on_reply = on_reply
        self._on_reply_stream = on_reply_stream
        self._on_dismiss = on_dismiss
        self._on_cursor_hide = on_cursor_hide
        self._on_cursor_restore = on_cursor_restore
        self._on_passthrough = on_passthrough
        self._on_drop_hide = on_drop_hide

        self.wake_enabled = True
        self.busy = False
        self._cancelled = False
        self._conv_seq = 0

    def start(self) -> None:
        threading.Thread(target=self.run_wake_loop, name="atlas-wake", daemon=True).start()

    def cancel(self) -> None:
        self._conv_seq += 1
        self._cancelled = True
        self.mic.stream_pcm = False
        self.mic.active_mode = False
        self.runner.abort_live_session()
        self.runner.cancel()
        self.mic.clear()
        self.busy = False

    def trigger_push_to_talk(self) -> None:
        if self.busy:
            return
        self.busy = True
        self._cancelled = False
        threading.Thread(target=self.run_push_to_talk, name="atlas-ptt", daemon=True).start()

    def run_push_to_talk(self) -> None:
        self.runner.reset_conversation()
        self.run_conversation(initial_timeout_s=8.0)

    def run_wake_loop(self) -> None:
        detector = StreamingWakeDetector(sample_rate=self.mic.sr)
        while True:
            if not self.wake_enabled or self.busy:
                self.mic.wake_streaming = False
                time.sleep(0.15)
                continue
            self.mic.wake_streaming = True
            try:
                chunk = self.mic.wake_pcm.get(timeout=0.2)
            except queue.Empty:
                continue
            if not self.wake_enabled or self.busy:
                self.mic.wake_streaming = False
                continue
            try:
                kw = detector.feed(chunk)
                if not kw:
                    continue
                log_flow("wake_hit", f"kw={kw!r}")
                self.mic.wake_streaming = False
                detector.reset()
                self.busy = True
                self._cancelled = False
                self.runner.reset_conversation()
                self.run_conversation(initial_timeout_s=8.0)
                detector.reset()
            except Exception:
                time.sleep(0.2)

    def run_live_turn(self, timeout_s: float, *, in_followup: bool, reply_typing_s: float = 0.0) -> str | None:
        """Keep Atlas in listening mode while Brain works and replies across the turn."""
        task_text = (
            "Continue the active conversation and carry out the user's request."
            if in_followup
            else "Carry out the user's spoken request."
        )
        actions_taken: list[str] = []
        working = False

        def handle_output_line(line: str) -> None:
            nonlocal working
            line = line.rstrip()
            if line.startswith("stream_reply: "):
                msg_txt = clean_reply_text(line[len("stream_reply: "):].strip())
                if msg_txt and self._on_reply_stream is not None:
                    self._on_reply_stream(msg_txt)
                return
            m_turn = _TURN_RE.match(line)
            if m_turn:
                working = True
                self._on_state("listening_working", f"Turn {m_turn.group(1)}...")
                return
            m_cmd = _CMD_RE.match(line)
            if m_cmd:
                body = m_cmd.group(1).strip()
                if body.startswith("wait "):
                    return
                if body.startswith("say "):
                    msg_txt = clean_reply_text(body[4:].strip().strip('"'))
                    if msg_txt:
                        self._on_reply(msg_txt)
                    return
                if not body.startswith("done ") and body != "exit" and not body.startswith("exit "):
                    actions_taken.append(body)
                working = True
                self._on_passthrough(True)
                self._on_state("listening_acting", body[:55])
                if _COORD_RE.match(body):
                    self._on_cursor_hide()
            elif "provider error:" in line or "result: error" in line:
                outcome = line.split(":", 1)[-1].strip()[:60]
                self._on_state("error", outcome)

        self.mic.clear()
        self.mic.active_mode = True
        if self.runner.uses_live_audio():
            self.mic.stream_pcm = True
        self.runner.start_live_session(self.mic.live_pcm, task_text, on_line=handle_output_line)
        self._on_state("listening", "Listening...")

        deadline = time.monotonic() + max(0.0, reply_typing_s) + timeout_s
        wav: bytes | None = None
        try:
            while time.monotonic() < deadline and not self._cancelled:
                if self.mic.is_speaking:
                    deadline = max(deadline, time.monotonic() + 6.0)
                remaining = max(0.05, deadline - time.monotonic())
                try:
                    wav = self.mic.utterances.get(timeout=min(0.1, remaining))
                    break
                except queue.Empty:
                    continue
        finally:
            self.mic.stream_pcm = False
            self.mic.active_mode = False

        if not wav or self._cancelled:
            self.runner.abort_live_session()
            return None

        self._on_dismiss()
        if not working:
            self._on_state("listening_working", "Thinking...")
        log_flow("agent_start", f"<audio:{len(wav)}B> followup={int(in_followup)}")

        try:
            status, runner_summary = self.runner.finish_live_speech(wav)
            if status == "exit":
                return "__EXIT__"
            if status == "error":
                self._on_state("error", runner_summary[:60])
                return runner_summary or "couldn't do that right now"
            self._on_state("listening", "Listening...")
            final_msg = clean_reply_text(runner_summary.strip())
            return final_msg or "all set!"
        finally:
            self._on_drop_hide()
            self._on_cursor_restore()

    def run_conversation(self, initial_timeout_s: float = 8.0) -> None:
        self._conv_seq += 1
        my_seq = self._conv_seq
        self.busy = True
        self._cancelled = False
        in_followup = False
        reply_typing_s = 0.0

        try:
            while not self._cancelled and my_seq == self._conv_seq:
                msg = self.run_live_turn(
                    5.0 if in_followup else initial_timeout_s,
                    in_followup=in_followup,
                    reply_typing_s=reply_typing_s,
                )
                if not msg or msg == "__EXIT__" or self._cancelled or my_seq != self._conv_seq:
                    return
                in_followup = True
                reply_typing_s = min(6.0, len(" ".join(msg.split())) / 95.0)
                self._on_reply(msg)
        finally:
            if my_seq == self._conv_seq:
                self.runner.reset_conversation()
                self._on_dismiss()
                self._on_drop_hide()
                self._on_cursor_restore()
                self._on_state("idle", "Ready — Say 'Hey Atlas' or click")
                self.busy = False
