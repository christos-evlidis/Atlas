from __future__ import annotations

import threading
from datetime import datetime

from .env import APP_DIR

_LOG_DIR = APP_DIR / ".logs"
_LOG_FILE = _LOG_DIR / "atlas.log"
_LOCK = threading.Lock()


def log_flow(stage: str, msg: str = "", *, elapsed_ms: float | None = None) -> None:
    """Append a timestamped flow event to .logs/atlas.log."""
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    suffix = f" ({elapsed_ms:.1f}ms)" if elapsed_ms is not None else ""
    line = f"[{ts}] [{stage}] {msg}{suffix}\n"
    try:
        with _LOCK:
            _LOG_DIR.mkdir(parents=True, exist_ok=True)
            with _LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass
