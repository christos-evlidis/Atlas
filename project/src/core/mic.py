"""Always-on 16 kHz microphone capture with adaptive VAD and watchdog."""

from __future__ import annotations

import collections
import io
import queue
import threading
import time
import wave
from typing import Callable

import numpy as np
import sounddevice as sd

from .logger import log_flow


def encode_wav(frames: list[np.ndarray], sample_rate: int = 16000) -> bytes:
    audio = np.concatenate(frames, axis=0)
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if 0.0001 < peak < 0.7:
        audio = audio * (0.7 / peak)
    pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def encode_pcm16(chunk: np.ndarray) -> bytes:
    return (np.clip(chunk, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


def enqueue_latest(q: queue.Queue[bytes], item: bytes) -> None:
    if q.full():
        try:
            q.get_nowait()
        except queue.Empty:
            pass
    q.put_nowait(item)


class ContinuousMic:
    """Always-on mic with pre-roll buffer, live PCM streaming, adaptive floor, and live level."""

    def __init__(self, sample_rate: int = 16000, on_speech_pause: Callable[[], None] | None = None) -> None:
        self.sr = sample_rate
        self.chunk = int(sample_rate * 0.05)
        self.on_speech_pause = on_speech_pause
        self.utterances: queue.Queue[bytes] = queue.Queue(maxsize=6)
        self.live_pcm: queue.Queue[bytes] = queue.Queue(maxsize=250)
        self.wake_pcm: queue.Queue[np.ndarray] = queue.Queue(maxsize=250)
        self._pre_roll: collections.deque[np.ndarray] = collections.deque(maxlen=10)
        self._frames: list[np.ndarray] = []
        self._in_speech = False
        self._silent_chunks = 0
        self.stream_pcm = False
        self.wake_streaming = False
        self._noise_floor = 0.0002
        self._agc_gain = 1.0
        self.live_level = 0.0
        self.active_mode = False
        self._stream: sd.InputStream | None = None
        self._stream_lock = threading.Lock()
        self._last_cb_at = 0.0
        self._wd_stop = threading.Event()
        self._wd_thread: threading.Thread | None = None

    @property
    def is_speaking(self) -> bool:
        return self._in_speech

    def open_stream(self) -> None:
        stream = sd.InputStream(
            samplerate=self.sr,
            channels=1,
            dtype="float32",
            blocksize=self.chunk,
            callback=self.handle_audio_chunk,
        )
        stream.start()
        self._stream = stream
        self._last_cb_at = time.monotonic()

    def close_stream(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def watch_stream(self) -> None:
        while not self._wd_stop.wait(3.0):
            with self._stream_lock:
                stalled = (
                    self._stream is None
                    or not getattr(self._stream, "active", False)
                    or (time.monotonic() - self._last_cb_at) > 5.0
                )
                if not stalled:
                    continue
                self.close_stream()
                try:
                    self.open_stream()
                    log_flow("mic_restart", "reopened stalled InputStream")
                except Exception as exc:
                    log_flow("mic_restart_err", str(exc))

    def start(self) -> None:
        with self._stream_lock:
            if self._stream is None:
                self.open_stream()
            if self._wd_thread is None or not self._wd_thread.is_alive():
                self._wd_stop.clear()
                self._wd_thread = threading.Thread(target=self.watch_stream, name="atlas-mic-wd", daemon=True)
                self._wd_thread.start()

    def stop(self) -> None:
        self._wd_stop.set()
        with self._stream_lock:
            self.close_stream()

    def clear(self) -> None:
        self._in_speech = False
        self._silent_chunks = 0
        self._frames = []
        self._pre_roll.clear()
        for q in (self.utterances, self.live_pcm, self.wake_pcm):
            while not q.empty():
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def handle_audio_chunk(self, indata: np.ndarray, _frames: int, _time_info, _status) -> None:
        self._last_cb_at = time.monotonic()
        chunk = indata[:, 0].copy()
        rms = float(np.sqrt(np.mean(chunk * chunk)))
        peak = float(np.max(np.abs(chunk))) if chunk.size else 0.0
        thresh = max(0.0004, self._noise_floor * (2.2 if self.active_mode else 2.8))

        desired = min(60.0, max(1.0, 0.16 / max(rms, 1e-4)))
        if peak > 1e-4:
            desired = min(desired, 0.85 / peak)
        if desired < self._agc_gain:
            # Fast attack when signal gets louder so speech never clips.
            self._agc_gain = 0.20 * self._agc_gain + 0.80 * desired
        else:
            # Moderate release when signal gets quieter to lift far-field speech.
            self._agc_gain = 0.90 * self._agc_gain + 0.10 * desired

        boosted = np.clip(chunk * self._agc_gain, -0.95, 0.95).astype(np.float32) if self._agc_gain > 1.05 else chunk
        if self.wake_streaming:
            enqueue_latest(self.wake_pcm, boosted)

        norm = min(1.0, max(0.0, (rms - self._noise_floor) / max(0.008, self._noise_floor * 25.0)))
        self.live_level = 0.55 * self.live_level + 0.45 * (norm ** 0.65)

        if not self._in_speech:
            self._pre_roll.append(chunk)
            if rms >= thresh:
                self._in_speech = True
                self._silent_chunks = 0
                self._frames = list(self._pre_roll) + [chunk]
                if self.stream_pcm:
                    for fr in self._frames:
                        fr_b = np.clip(fr * self._agc_gain, -0.95, 0.95).astype(np.float32) if self._agc_gain > 1.05 else fr
                        enqueue_latest(self.live_pcm, encode_pcm16(fr_b))
            else:
                self._noise_floor = 0.92 * self._noise_floor + 0.08 * min(rms, 0.02)
        else:
            self._frames.append(chunk)
            if self.stream_pcm:
                enqueue_latest(self.live_pcm, encode_pcm16(boosted))
            if rms >= thresh * 0.75:
                self._silent_chunks = 0
            else:
                self._silent_chunks += 1
                if self.active_mode and self._silent_chunks == 1 and len(self._frames) >= 4 and self.on_speech_pause is not None:
                    try:
                        self.on_speech_pause()
                    except Exception:
                        pass
            silence_limit = 11 if self.active_mode else 5
            if self._silent_chunks >= silence_limit or len(self._frames) >= 500:
                tail_floor = max(0.0003, self._noise_floor * 1.2)
                end_idx = len(self._frames)
                while end_idx > 12 and float(np.sqrt(np.mean(self._frames[end_idx - 1] * self._frames[end_idx - 1]))) < tail_floor:
                    end_idx -= 1
                trimmed = self._frames[: min(len(self._frames), max(12, end_idx + 12))]
                if len(trimmed) >= 12:
                    if self.stream_pcm:
                        enqueue_latest(self.live_pcm, b"")
                    enqueue_latest(self.utterances, encode_wav(trimmed, self.sr))
                self._in_speech = False
                self._silent_chunks = 0
                self._frames = []
                self._pre_roll.clear()
