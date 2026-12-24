"""Persistent Gemini Live speech-to-text WebSocket streamer."""

from __future__ import annotations

import asyncio
import base64
import json
import queue
import time
from typing import Any, Callable

import websockets

from ...core.env import active_gemini_stt_model, gemini_api_key
from ...core.logger import log_flow

_WS_URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


class LiveSession:
    """Streams live 16 kHz PCM during listening and returns the final text transcript."""

    def __init__(self) -> None:
        self._ws = None
        self._ws_model = ""
        self._dirty = False
        self._connect_lock: asyncio.Lock | None = None
        self._connect_loop: asyncio.AbstractEventLoop | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._audio_task: asyncio.Task | None = None
        self._recv_task: asyncio.Task | None = None
        self._reader_done: asyncio.Event | None = None
        self._stop_listen = False
        self._abort_audio = False
        self._audio_started = False
        self._activity_ended = False
        self._transcript_parts: list[str] = []
        self._interim_text = ""
        self._on_partial: Callable[[str], None] | None = None
        self.last_transcript = ""

    def get_connect_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._connect_lock is None or self._connect_loop is not loop:
            self._connect_lock = asyncio.Lock()
            self._connect_loop = loop
        return self._connect_lock

    async def ensure_connected(self) -> tuple[Any, bool]:
        """Connect + configure Live STT WebSocket if needed. Returns (ws, reconnected)."""
        async with self.get_connect_lock():
            model = active_gemini_stt_model()
            if not model:
                raise RuntimeError("ATLAS_GEMINI_STT_MODEL is not set")
            if self._ws is not None and self._ws_model == model:
                try:
                    if getattr(self._ws, "close_code", None) is None:
                        return self._ws, False
                except Exception:
                    pass
                await self.close_socket()

            key = gemini_api_key()
            if not key:
                raise RuntimeError("GEMINI_API_KEY is not set")

            t0 = time.monotonic()
            ws = await websockets.connect(
                f"{_WS_URL}?key={key}",
                max_size=8 * 1024 * 1024,
                open_timeout=10,
                ping_interval=20,
                ping_timeout=10,
            )
            setup_msg = {
                "setup": {
                    "model": f"models/{model}",
                    "generationConfig": {"responseModalities": ["TEXT"]},
                    "inputAudioTranscription": {},
                    "realtimeInputConfig": {"automaticActivityDetection": {"disabled": True}},
                }
            }
            await ws.send(json.dumps(setup_msg))
            raw_setup = await asyncio.wait_for(ws.recv(), timeout=10)
            if "setupComplete" not in json.loads(raw_setup):
                await ws.close()
                raise RuntimeError(f"Unexpected Live STT setup response: {raw_setup[:160]}")

            self._ws = ws
            self._ws_model = model
            self._dirty = False
            log_flow("gemini_live_setup", f"model={model}", elapsed_ms=(time.monotonic() - t0) * 1000)
            return ws, True

    async def drain_stale(self, ws) -> None:
        """Discard any leftover queued server messages before beginning a new utterance."""
        while True:
            try:
                await asyncio.wait_for(ws.recv(), timeout=0.005)
            except asyncio.TimeoutError:
                return

    async def read_transcripts(self, ws) -> None:
        """Receive interim and final input transcriptions until generation completes after activityEnd."""
        try:
            while True:
                raw = await ws.recv()
                obj = json.loads(raw)
                sc = obj.get("serverContent") or {}
                it_interim = sc.get("interimInputTranscription") or {}
                updated = False
                if it_interim.get("text"):
                    self._interim_text = str(it_interim["text"])
                    updated = True
                it = sc.get("inputTranscription") or {}
                if it.get("text"):
                    self._transcript_parts.append(str(it["text"]))
                    updated = True
                if updated and self._on_partial is not None:
                    committed = " ".join(self._transcript_parts).strip()
                    interim = self._interim_text.strip()
                    partial = f"{committed} {interim}".strip() if interim and not committed.endswith(interim) else committed
                    partial = " ".join(partial.split())
                    if partial:
                        try:
                            self._on_partial(partial)
                        except Exception:
                            pass
                if self._activity_ended and (sc.get("generationComplete") or sc.get("turnComplete")):
                    return
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            if self._reader_done is not None:
                self._reader_done.set()

    def start_listen(self, live_pcm: queue.Queue[bytes], on_partial: Callable[[str], None] | None = None) -> None:
        """Start streaming live 16 kHz PCM chunks onto the Live STT WebSocket while speaking."""
        if self._audio_task is not None and not self._audio_task.done():
            self._audio_task.cancel()
        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()
        self._stop_listen = False
        self._abort_audio = False
        self._audio_started = False
        self._activity_ended = False
        self._transcript_parts = []
        self._interim_text = ""
        self._on_partial = on_partial
        self.last_transcript = ""
        self._reader_done = asyncio.Event()
        self._audio_task = asyncio.create_task(self.pump_audio(live_pcm))

    def stop_listen(self, *, had_speech: bool) -> None:
        """Signal end of listening (`had_speech=False` aborts silent/cancelled waits immediately)."""
        self._stop_listen = True
        if not had_speech:
            self._abort_audio = True

    async def pump_audio(self, live_pcm: queue.Queue[bytes]) -> None:
        try:
            ws, _ = await self.ensure_connected()
            await self.drain_stale(ws)

            while not self._abort_audio:
                try:
                    chunk = await asyncio.to_thread(live_pcm.get, True, 0.05)
                except queue.Empty:
                    if self._stop_listen:
                        break
                    continue

                if chunk == b"":
                    break

                if not self._audio_started:
                    self._dirty = True
                    try:
                        await ws.send(json.dumps({"realtimeInput": {"activityStart": {}}}))
                    except Exception:
                        await self.close_socket()
                        ws, _ = await self.ensure_connected()
                        self._dirty = True
                        await ws.send(json.dumps({"realtimeInput": {"activityStart": {}}}))
                    self._audio_started = True
                    self._recv_task = asyncio.create_task(self.read_transcripts(ws))

                # Coalesce buffered PCM chunks to minimize WebSocket frame overhead.
                buf = bytearray(chunk)
                end_marker = False
                while len(buf) < 6400:
                    try:
                        nxt = live_pcm.get_nowait()
                    except queue.Empty:
                        break
                    if nxt == b"":
                        end_marker = True
                        break
                    buf.extend(nxt)

                if buf:
                    await ws.send(json.dumps({
                        "realtimeInput": {"audio": {"mimeType": "audio/pcm;rate=16000", "data": base64.b64encode(bytes(buf)).decode("ascii")}}
                    }))
                if end_marker:
                    break

            if self._abort_audio:
                if self._audio_started:
                    await self.close_socket()
                if self._reader_done is not None:
                    self._reader_done.set()
                return

            if self._audio_started:
                self._activity_ended = True
                await ws.send(json.dumps({"realtimeInput": {"activityEnd": {}}}))
            elif self._reader_done is not None:
                self._reader_done.set()
        except asyncio.CancelledError:
            if self._reader_done is not None:
                self._reader_done.set()
        except Exception as exc:
            log_flow("gemini_live_audio_err", str(exc)[:140])
            await self.close_socket()
            if self._reader_done is not None:
                self._reader_done.set()

    async def finish_transcript(self, timeout_s: float = 2.0) -> str:
        """Finalize the live audio stream and return the clean transcribed text."""
        t0 = time.monotonic()
        if self._audio_task is not None:
            try:
                await self._audio_task
            except Exception:
                pass
            self._audio_task = None

        timed_out = False
        if self._reader_done is not None and not self._reader_done.is_set():
            try:
                await asyncio.wait_for(self._reader_done.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                timed_out = True

        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):
                pass
        self._recv_task = None

        text = " ".join(self._transcript_parts).strip() or self._interim_text.strip()
        text = " ".join(text.split())
        self.last_transcript = text
        dt_ms = (time.monotonic() - t0) * 1000
        log_flow("live_stt", f"model={self._ws_model or active_gemini_stt_model()} text={text[:90]!r}", elapsed_ms=dt_ms)
        if timed_out:
            await self.close_socket()
        return text

    async def close_socket(self) -> None:
        if self._recv_task is not None:
            self._recv_task.cancel()
            self._recv_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
            self._ws_model = ""
        self._dirty = False
        self._audio_started = False
        self._activity_ended = False

    def is_clean_connected(self) -> bool:
        return (
            not self._dirty
            and self._ws is not None
            and getattr(self._ws, "close_code", None) is None
        )

    async def close(self) -> None:
        self._abort_audio = True
        self._stop_listen = True
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reconnect_task = None
        if self._audio_task is not None:
            self._audio_task.cancel()
            try:
                await self._audio_task
            except (asyncio.CancelledError, Exception):
                pass
            self._audio_task = None
        await self.close_socket()

    async def reset_preconnected(self) -> None:
        """Close the prior conversation's WebSocket and immediately pre-connect a fresh session."""
        await self.close()
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        self._reconnect_task = asyncio.create_task(self.warm_reconnect())

    async def warm_reconnect(self) -> None:
        try:
            await self.ensure_connected()
        except Exception:
            pass
