"""Always-on streaming offline Vosk wake-word detection for Atlas."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import numpy as np

from .logger import log_flow

_WAKE_RE = re.compile(
    r"\b(?:(?:h(?:ey|ay|i|igh)|yo|o?kay)\s+)?atlas\b",
    re.IGNORECASE,
)

_VOSK_MODEL = None
_VOSK_LOCK = threading.Lock()


def _find_model_dir() -> Path | None:
    root = Path(__file__).resolve().parent.parent / "models" / "vosk-en"
    return root if root.is_dir() else None


def get_wake_spotter():
    """Lazily load and cache the offline vosk-en model."""
    global _VOSK_MODEL
    if _VOSK_MODEL is not None:
        return _VOSK_MODEL
    with _VOSK_LOCK:
        if _VOSK_MODEL is not None:
            return _VOSK_MODEL
        model_dir = _find_model_dir()
        if model_dir is None:
            log_flow("wake_model_missing", "vosk-en")
            return None
        try:
            import vosk

            vosk.SetLogLevel(-1)
            t0 = time.monotonic()
            _VOSK_MODEL = vosk.Model(str(model_dir))
            log_flow("wake_model", "vosk-en loaded", elapsed_ms=(time.monotonic() - t0) * 1000)
            return _VOSK_MODEL
        except Exception as exc:
            log_flow("wake_model_err", str(exc))
            return None


class StreamingWakeDetector:
    """Feeds live 16 kHz float32 chunks into Vosk for instant far-field wake detection."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._model = None
        self._rec = None

    def _new_recognizer(self):
        import vosk

        rec = vosk.KaldiRecognizer(self._model, self.sample_rate)
        rec.SetMaxAlternatives(5)
        return rec

    def ensure_ready(self) -> bool:
        if self._model is not None and self._rec is not None:
            return True
        model = get_wake_spotter()
        if model is None:
            return False
        self._model = model
        self._rec = self._new_recognizer()
        return True

    def reset(self) -> None:
        if self._model is not None:
            self._rec = self._new_recognizer()

    def _match_text(self, text: str) -> str | None:
        m = _WAKE_RE.search(text)
        return m.group(0).lower() if m else None

    def feed(self, pcm_f32: np.ndarray) -> str | None:
        """Process one audio chunk and return the matched wake phrase if triggered."""
        if not self.ensure_ready():
            return None
        assert self._rec is not None
        pcm16 = (np.clip(pcm_f32, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
        if self._rec.AcceptWaveform(pcm16):
            res = json.loads(self._rec.Result())
            cands = [a.get("text", "").strip() for a in res.get("alternatives", []) if a.get("text", "").strip()]
            if not cands and res.get("text", "").strip():
                cands = [res["text"].strip()]
            for cand in cands:
                hit = self._match_text(cand)
                if hit:
                    self._rec.Reset()
                    return hit
        else:
            partial = json.loads(self._rec.PartialResult()).get("partial", "").strip()
            if partial:
                hit = self._match_text(partial)
                if hit:
                    self._rec.Reset()
                    return hit
        return None
