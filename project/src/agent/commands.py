"""Line-command grammar and streaming parser for Atlas."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..input.keys import normalize_key, parse_combo

VERBS = {
    "move",
    "click",
    "double",
    "drag",
    "scroll",
    "type",
    "press",
    "hold",
    "release",
    "wait",
    "shell",
    "say",
    "done",
    "exit",
}

VERB_ALIASES = {
    "doubleclick": "double",
    "double_click": "double",
    "dblclick": "double",
    "rightclick": "click",
    "right_click": "click",
    "mouse_move": "move",
    "hover": "move",
    "key": "press",
    "hotkey": "press",
    "keypress": "press",
    "sleep": "wait",
    "finish": "done",
    "write": "type",
}

POINTER_VERBS = {"move", "click", "double", "drag", "scroll"}
MUTATING_VERBS = {"click", "double", "drag", "type", "press", "hold", "scroll"}
MAX_WAIT_MS = 10_000
MAX_TYPE_CHARS = 2_000

_NUM = r"-?\d+(?:\.\d+)?"
_PREFIX_RE = re.compile(r"^\s*(?:[-*•]\s+|\d+[.)]\s+)?`?")
_QUOTED_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"')


@dataclass
class Command:
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    as_written: str = ""


def unescape_text(s: str) -> str:
    return (
        s.replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )


def extract_string_arg(rest: str) -> str:
    s = rest.strip().replace("\u201c", '"').replace("\u201d", '"')
    m = _QUOTED_RE.match(s)
    if m:
        return unescape_text(m.group(1))
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return unescape_text(s[1:-1])
    return s


def extract_numbers(rest: str) -> list[float]:
    return [float(x) for x in re.findall(_NUM, rest)]


def parse_line(line: str) -> Command | None:
    """Parse a single command line into a Command, or None if prose/empty."""
    raw = line.strip()
    if not raw or raw.startswith("```") or raw.startswith("#"):
        return None
    s = _PREFIX_RE.sub("", raw).rstrip("`").strip()
    if not s:
        return None

    # Allow function-call style: click(10, 20) -> click 10 20
    m_fn = re.match(r"^([a-zA-Z_]+)\s*\((.*)\)\s*$", s)
    if m_fn:
        head, rest = m_fn.group(1).lower(), m_fn.group(2).replace(",", " ").strip()
    else:
        parts = s.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

    orig_head = head
    verb = VERB_ALIASES.get(head, head)
    if verb not in VERBS:
        return None

    if verb in ("type", "shell", "say", "done", "exit"):
        txt = extract_string_arg(rest)
        if verb == "type":
            txt = txt[:MAX_TYPE_CHARS]
        return Command(verb=verb, args={"text": txt}, as_written=f'{verb} "{txt[:60]}"' if txt else verb)

    if verb == "wait":
        ns = extract_numbers(rest)
        ms = int(min(MAX_WAIT_MS, max(10, ns[0]))) if ns else 500
        return Command(verb="wait", args={"ms": ms}, as_written=f"wait {ms}")

    if verb == "move":
        ns = extract_numbers(rest)
        if len(ns) < 2:
            return None
        return Command(verb="move", args={"x": ns[0], "y": ns[1]}, as_written=f"move {int(ns[0])} {int(ns[1])}")

    if verb == "double":
        ns = extract_numbers(rest)
        if len(ns) < 2:
            return None
        return Command(verb="double", args={"x": ns[0], "y": ns[1], "button": "left", "count": 2}, as_written=f"double {int(ns[0])} {int(ns[1])}")

    if verb == "click":
        ns = extract_numbers(rest)
        if len(ns) < 2:
            return None
        low = rest.lower()
        button = "right" if ("right" in low or orig_head in ("rightclick", "right_click")) else ("middle" if "middle" in low else "left")
        m_cnt = re.search(r"\bx(\d+)\b", low)
        count = max(1, min(3, int(m_cnt.group(1)))) if m_cnt else 1
        return Command(
            verb="click",
            args={"x": ns[0], "y": ns[1], "button": button, "count": count},
            as_written=f"click {int(ns[0])} {int(ns[1])}" + (f" {button}" if button != "left" else ""),
        )

    if verb == "drag":
        ns = extract_numbers(rest)
        if len(ns) < 4:
            return None
        return Command(
            verb="drag",
            args={"x1": ns[0], "y1": ns[1], "x2": ns[2], "y2": ns[3], "button": "left"},
            as_written=f"drag {int(ns[0])} {int(ns[1])} {int(ns[2])} {int(ns[3])}",
        )

    if verb == "scroll":
        ns = extract_numbers(rest)
        if len(ns) == 3:
            return Command(
                verb="scroll",
                args={"x": ns[0], "y": ns[1], "dx": 0.0, "dy": ns[2]},
                as_written=f"scroll {int(ns[0])} {int(ns[1])} 0 {int(ns[2])}",
            )
        if len(ns) < 4:
            return None
        return Command(
            verb="scroll",
            args={"x": ns[0], "y": ns[1], "dx": ns[2], "dy": ns[3]},
            as_written=f"scroll {int(ns[0])} {int(ns[1])} {int(ns[2])} {int(ns[3])}",
        )

    if verb == "press":
        if not rest:
            return None
        try:
            keys = parse_combo(rest.split()[0])
        except Exception:
            return None
        if not keys:
            return None
        return Command(verb="press", args={"keys": keys}, as_written=f"press {'+'.join(keys)}")

    if verb in ("hold", "release"):
        toks = rest.lower().split()
        if not toks:
            return None
        if toks[0] == "mouse":
            btn = toks[1] if len(toks) > 1 and toks[1] in ("left", "right", "middle") else "left"
            return Command(verb=verb, args={"key": "mouse", "button": btn}, as_written=f"{verb} mouse {btn}")
        key = normalize_key(toks[0])
        if not key:
            return None
        return Command(verb=verb, args={"key": key}, as_written=f"{verb} {key}")

    return None


class LineParser:
    """Incremental line-by-line parser for streamed model output."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[Command]:
        self._buf += chunk
        out: list[Command] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            cmd = parse_line(line)
            if cmd is not None:
                out.append(cmd)
        return out

    def flush(self) -> list[Command]:
        if not self._buf.strip():
            self._buf = ""
            return []
        cmd = parse_line(self._buf)
        self._buf = ""
        return [cmd] if cmd is not None else []
