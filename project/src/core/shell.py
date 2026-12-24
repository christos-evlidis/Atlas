"""Silent Windows app launching via Win32 ShellExecuteW and OS PowerShell fallback."""

from __future__ import annotations

import ctypes
import re
import subprocess
import time

from .logger import log_flow

_URL_RE = re.compile(r"(https?://|chrome://|edge://|about:|\bwww\.)", re.I)
_START_PROCESS_RE = re.compile(
    r"^\s*(?:Start-Process|start)\s+(?:-FilePath\s+)?(?:'([^']+)'|\"([^\"]+)\"|([^\s;|&><`$]+))\s*$",
    re.I,
)


def contains_url(cmd: str) -> bool:
    """Return True when `cmd` targets a web or browser URL."""
    return bool(_URL_RE.search(cmd))


def extract_launch_target(cmd: str) -> str | None:
    """Extract a standalone app/protocol target from a simple Start-Process command."""
    if any(ch in cmd for ch in (";", "|", "&", ">", "<", "`", "$", "\n", "\r")):
        return None
    m = _START_PROCESS_RE.match(cmd)
    if not m:
        return None
    return (m.group(1) or m.group(2) or m.group(3) or "").strip()


def start_file_win32(target: str) -> bool:
    """Launch an app or protocol URI directly via Win32 ShellExecuteW."""
    ret = int(ctypes.windll.shell32.ShellExecuteW(None, "open", target, None, None, 1))
    if ret > 32:
        return True
    if not any(ch in target for ch in (":", ".", "\\", "/")):
        ret_uri = int(ctypes.windll.shell32.ShellExecuteW(None, "open", f"{target}:", None, None, 1))
        return ret_uri > 32
    return False


def run_powershell(cmd: str, timeout_s: float = 10.0) -> tuple[bool, str]:
    """Run an OS command or fast Win32 app launch (rejecting browser/web URLs)."""
    t0 = time.monotonic()
    if contains_url(cmd):
        msg = "URLs must not be opened via shell; open the browser app and navigate via the GUI."
        log_flow("shell_blocked", f"cmd={cmd[:80]!r}", elapsed_ms=(time.monotonic() - t0) * 1000)
        return False, msg

    target = extract_launch_target(cmd)
    if target:
        try:
            if start_file_win32(target):
                log_flow("shell_exec", f"target={target!r}", elapsed_ms=(time.monotonic() - t0) * 1000)
                return True, "ok"
        except Exception:
            pass

    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        ok = proc.returncode == 0
        summary = out or err or ("ok" if ok else f"exit {proc.returncode}")
        log_flow("shell", f"ok={int(ok)} cmd={cmd[:80]!r} out={summary[:80]!r}", elapsed_ms=(time.monotonic() - t0) * 1000)
        return ok, summary
    except Exception as exc:
        log_flow("shell_err", f"cmd={cmd[:80]!r} err={exc}", elapsed_ms=(time.monotonic() - t0) * 1000)
        return False, str(exc)
