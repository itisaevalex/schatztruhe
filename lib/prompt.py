"""
Prompt — multi-channel secret entry (tmux popup → zenity → terminal stdin).

The MCP / CLI flow calls ``prompt_for_secret(name, reason)`` and gets back the
pasted value (or ``None`` on cancel / timeout). The pasted value is read from
the user via the most-appropriate available channel:

  1. **tmux display-popup** — if we're invoked from inside tmux (``$TMUX`` is
     set). Opens a modal popup IN THE CURRENT TMUX SESSION with a masked
     prompt. Survives terminal-app switching.
  2. **zenity / yad** — GUI fallback when not in tmux. Native masked-input
     dialog from the desktop environment.
  3. **getpass.getpass on the caller's tty** — last resort; works in any
     terminal but pollutes the caller's pane.

Masking: every channel hides input from the screen and from terminal history.
The value is never echoed and never enters the shell's command-line argument
list (so ``ps`` snooping doesn't catch it either).
"""
from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional


# Bounded so a forgotten popup doesn't hang an agent forever.
DEFAULT_TIMEOUT_SECONDS = 300


def prompt_for_secret(
    name: str,
    reason: str = "",
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    channel: Optional[str] = None,
) -> Optional[str]:
    """Block until the user pastes a value for ``name``, or return None on
    cancel/timeout/no-tty.

    ``channel`` overrides auto-detect: "tmux" | "zenity" | "tty".
    """
    selected = channel or _pick_channel()
    if selected == "tmux":
        return _prompt_tmux(name, reason, timeout=timeout)
    if selected == "zenity":
        return _prompt_zenity(name, reason, timeout=timeout)
    if selected == "tty":
        return _prompt_tty(name, reason)
    return None


def _pick_channel() -> str:
    """Auto-detect the best available channel for the current environment."""
    if os.environ.get("TMUX") and shutil.which("tmux"):
        return "tmux"
    if shutil.which("zenity"):
        return "zenity"
    if sys.stdin.isatty():
        return "tty"
    return "none"


# ---------- Channel: tmux popup ----------

def _prompt_tmux(name: str, reason: str, *, timeout: int) -> Optional[str]:
    """Open a tmux display-popup in the current session, masked input,
    write the pasted value to a temp file the parent reads back."""
    if not os.environ.get("TMUX"):
        return None
    out_path = Path(tempfile.mkdtemp(prefix="schatz-")) / "value"
    helper = _write_tty_helper(name, reason, out_path)
    try:
        cmd = [
            "tmux", "display-popup",
            "-E",              # close on exit, propagate exit code
            "-w", "70%",
            "-h", "40%",
            "-T", f"schatz · paste {name}",
            "bash", str(helper),
        ]
        try:
            proc = subprocess.run(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0:
            return None
        if not out_path.exists():
            return None
        value = out_path.read_text(encoding="utf-8").rstrip("\n")
        return value or None
    finally:
        _cleanup(out_path)


def _write_tty_helper(name: str, reason: str, out_path: Path) -> Path:
    """Write a tiny bash helper that does the masked read inside the popup."""
    reason_line = f"  reason: {reason}\n" if reason else ""
    script = (
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"printf '🔑 schatztruhe needs %s\\n' '{_shell_quote(name)}'\n"
        f"printf '%s' '{_shell_quote(reason_line)}'\n"
        "printf '\\n'\n"
        "printf '  (paste the value; input is masked. Ctrl+C to cancel.)\\n'\n"
        "printf '\\n'\n"
        "printf '> '\n"
        "IFS= read -rs value\n"
        "printf '\\n✓ received (%d bytes) — validating...\\n' \"${#value}\"\n"
        f"printf '%s\\n' \"$value\" > {_shell_quote(str(out_path))}\n"
    )
    helper = out_path.parent / "helper.sh"
    helper.write_text(script, encoding="utf-8")
    os.chmod(helper, 0o700)
    return helper


def _shell_quote(s: str) -> str:
    """Single-quote a string for safe bash embedding."""
    return s.replace("'", "'\\''")


# ---------- Channel: zenity ----------

def _prompt_zenity(name: str, reason: str, *, timeout: int) -> Optional[str]:
    """Fall back to a GUI masked-password dialog."""
    zenity = shutil.which("zenity")
    if not zenity:
        return None
    title = f"schatztruhe · {name}"
    text = f"Paste value for {name}"
    if reason:
        text += f"\n\nReason: {reason}"
    # MED-3 (2026-05-31): pass reason as `--text` argv. Previous version sent
    # it on stdin, which `zenity --password` silently discards — the user saw
    # only the title, not the reason.
    cmd = [zenity, "--password", "--title", title, f"--text={text}"]
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.rstrip("\n")
    return value or None


# ---------- Channel: tty stdin ----------

def _prompt_tty(name: str, reason: str) -> Optional[str]:
    """Read directly from the caller's tty with getpass (no echo)."""
    if not sys.stdin.isatty():
        return None
    if reason:
        print(f"reason: {reason}", file=sys.stderr)
    try:
        value = getpass.getpass(f"paste {name} (input hidden): ")
    except (EOFError, KeyboardInterrupt):
        return None
    return value or None


# ---------- Cleanup ----------

def _cleanup(out_path: Path) -> None:
    """Best-effort wipe of the temp dir we created."""
    try:
        out_path.parent.joinpath("helper.sh").unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)
        out_path.parent.rmdir()
    except OSError:
        pass
