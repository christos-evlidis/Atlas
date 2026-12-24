"""Prompt loader (loads and caches prompts/*.md, reloading on edits)."""

from __future__ import annotations

from ..core.env import BUNDLE_DIR

_PROMPTS_DIR = BUNDLE_DIR / "src" / "prompts"
_PROMPT_CACHE: dict[str, tuple[float, str]] = {}


def load_prompt(name: str) -> str:
    """Load and cache `src/prompts/<name>.md` (reloading automatically on edits)."""
    path = _PROMPTS_DIR / f"{name}.md"
    mtime = path.stat().st_mtime
    cached = _PROMPT_CACHE.get(name)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    raw = path.read_text(encoding="utf-8")
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            raw = parts[2]
    text = raw.strip()
    _PROMPT_CACHE[name] = (mtime, text)
    return text


def load_agent_prompt() -> str:
    """Load and cache the main agent system prompt from prompts/agent.md."""
    return load_prompt("agent")
