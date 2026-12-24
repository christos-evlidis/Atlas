"""Canonical key names, aliases, and Windows virtual-key codes."""

from __future__ import annotations

VK_NAMES: dict[str, int] = {
    **{ch: ord(ch.upper()) for ch in "abcdefghijklmnopqrstuvwxyz"},
    **{ch: ord(ch) for ch in "0123456789"},
    "=": 0xBB,
    "+": 0xBB,
    "-": 0xBD,
    "[": 0xDB,
    "]": 0xDD,
    "'": 0xDE,
    ";": 0xBA,
    "\\": 0xDC,
    ",": 0xBC,
    "/": 0xBF,
    ".": 0xBE,
    "`": 0xC0,
    "return": 0x0D,
    "tab": 0x09,
    "space": 0x20,
    "delete": 0x08,
    "escape": 0x1B,
    "forwarddelete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "help": 0x2F,
    "capslock": 0x14,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "mute": 0xAD,
    "cmd": 0x5B,
    "shift": 0xA0,
    "option": 0xA4,
    "control": 0xA2,
    "rightcmd": 0x5C,
    "rightshift": 0xA1,
    "rightoption": 0xA5,
    "rightcontrol": 0xA3,
}

EXTENDED_VKS = frozenset(
    {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x90, 0x2C, 0x91, 0x5B, 0x5C, 0xA3, 0xA5}
)

ALIASES: dict[str, str] = {
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
    "rightwin": "rightcmd",
    "rightalt": "rightoption",
    "rightctrl": "rightcontrol",
    "alt": "option",
    "opt": "option",
    "ctrl": "control",
    "ctl": "control",
    "enter": "return",
    "ret": "return",
    "esc": "escape",
    "backspace": "delete",
    "bksp": "delete",
    "del": "forwarddelete",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "page_up": "pageup",
    "page_down": "pagedown",
    "arrowleft": "left",
    "arrowright": "right",
    "arrowup": "up",
    "arrowdown": "down",
    "spacebar": "space",
    "minus": "-",
    "equal": "=",
    "equals": "=",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "quote": "'",
    "backtick": "`",
    "grave": "`",
    "plus": "+",
}

MODIFIERS = frozenset(
    {"cmd", "shift", "option", "control", "rightcmd", "rightshift", "rightoption", "rightcontrol"}
)


def normalize_key(name: str) -> str | None:
    """Return the canonical key name, or None if unknown."""
    k = name.strip().lower()
    if not k:
        return None
    if len(k) == 1 and k in VK_NAMES:
        return k
    # Keep literal Delete distinct from Backspace (0x08).
    if k == "delete":
        return "forwarddelete"
    k = ALIASES.get(k, k)
    return k if k in VK_NAMES else None


def parse_combo(combo: str) -> list[str] | None:
    """Parse combos like `"ctrl+shift+t"` into canonical key names, or None if invalid."""
    text = combo.strip()
    if text == "+":
        return None
    parts = [p for p in text.replace(" ", "").split("+")]
    if parts and parts[-1] == "" and text.endswith("++"):
        parts = parts[:-2] + ["+"]
    keys: list[str] = []
    for p in parts:
        if not p:
            return None
        n = normalize_key(p)
        if n is None:
            return None
        keys.append(n)
    return keys or None
