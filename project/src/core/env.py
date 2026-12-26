"""Lightweight .env loader and Gemini configuration resolution."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
ENV_PATH = APP_DIR / ".env"


def load_env(path: Path = ENV_PATH, *, override: bool = False) -> None:
    """Load key=value pairs from .env into os.environ."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if val and (override or not os.environ.get(key)):
            os.environ[key] = val


def gemini_api_key() -> str:
    load_env()
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def active_gemini_model() -> str:
    """Primary Gemini vision model from ATLAS_GEMINI_AGENT_MODEL (default gemini-4-helium)."""
    load_env()
    return os.environ.get("ATLAS_GEMINI_AGENT_MODEL", "gemini-4-helium").strip() or "gemini-4-helium"


def active_gemini_uia_model() -> str:
    """Primary Gemini UIA text-only model from ATLAS_GEMINI_UIA_MODEL (default gemini-4-helium)."""
    load_env()
    return os.environ.get("ATLAS_GEMINI_UIA_MODEL", "gemini-4-helium").strip() or "gemini-4-helium"


def active_gemini_stt_model() -> str:
    """Live streaming speech-to-text model from ATLAS_GEMINI_STT_MODEL (default gemini-3.5-transcribe-live)."""
    load_env()
    return os.environ.get("ATLAS_GEMINI_STT_MODEL", "gemini-3.5-transcribe-live").strip()


def active_gemini_router_model() -> str:
    """Fast router classifier model from ATLAS_GEMINI_ROUTER_MODEL (default gemini-3.1-flash-lite)."""
    load_env()
    return os.environ.get("ATLAS_GEMINI_ROUTER_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite"


def active_gemini_conversation_model() -> str:
    """Fast conversational reply model from ATLAS_GEMINI_CONVERSATION_MODEL (default gemini-3.5-flash-lite)."""
    load_env()
    return os.environ.get("ATLAS_GEMINI_CONVERSATION_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
