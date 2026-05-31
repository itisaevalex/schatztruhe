"""
Store — read/write the central key file.

Format:
  ``~/.schatztruhe/env`` — one ``KEY=value`` per line, chmod 600. Values are
  wrapped in single quotes if they contain shell-special characters; this keeps
  the file source-able from bash (``set -a && . ~/.schatztruhe/env && set +a``)
  AND parseable by us. Lines starting with ``#`` are comments.

  ``~/.schatztruhe/meta.toml`` — sidecar with per-key metadata (description,
  provider, last_added, last_tested). Strictly optional; missing entries
  default to empty.

Atomicity:
  Every write goes through a tmp file in the same directory + ``Path.replace()``.
  Readers always see either the old or the new contents — never a partial write.

Permissions:
  The env file is forced to ``chmod 600`` on every write. The directory itself
  is ``chmod 700`` on first creation.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


# ---------- Paths ----------

ROOT = Path(os.environ.get("SCHATZTRUHE_ROOT", Path.home() / ".schatztruhe"))
ENV_FILE = ROOT / "env"
META_FILE = ROOT / "meta.toml"
AUDIT_FILE = ROOT / "audit.jsonl"
USER_PROVIDERS_DIR = ROOT / "providers"

# Key-name validation: alphanumerics, underscores, digits — same shape as
# POSIX shell variable names. Rejecting hyphens / dots / spaces avoids subtle
# shell-export breakage and accidental command injection in `schatz request`.
KEY_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")

# Reserved env var names that we refuse to store, even though they pass the
# regex above. The risk is self-inflicted but easy: `schatz request PATH` with
# a typo'd value silently breaks every subsequent shell (the bashrc hook would
# overwrite the real PATH), and a stored `LD_PRELOAD` / `BASH_ENV` would inject
# into every subprocess `schatz run` spawns. Caught in adversarial review
# (HIGH-1) 2026-05-31.
RESERVED_ENV_VARS = frozenset({
    # Shell / system load path
    "PATH", "HOME", "USER", "SHELL", "PWD", "OLDPWD",
    "IFS", "PS1", "PS2", "PS4", "TERM", "LANG", "LC_ALL",
    # Dynamic linker hooks — code injection vectors
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES",
    # Shell start-up hooks
    "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND",
    # Python / Node / Ruby module load paths
    "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME",
    "NODE_OPTIONS", "NODE_PATH", "RUBYOPT", "RUBYLIB",
    # schatztruhe's own knobs
    "SCHATZTRUHE_ROOT", "SCHATZTRUHE_REPO",
})


def ensure_root() -> None:
    """Idempotent. Creates ~/.schatztruhe/ with 0700 perms."""
    ROOT.mkdir(parents=True, exist_ok=True)
    # Tighten perms in case the dir pre-existed with looser ones.
    try:
        os.chmod(ROOT, 0o700)
    except OSError:
        pass


# ---------- Name validation ----------

def is_valid_name(name: str) -> bool:
    """True if ``name`` is a legal env-var-style key name.

    Rules: uppercase letter first; then uppercase letters, digits, underscores;
    2-128 chars total. Matches the shape every API SDK env var follows
    (OPENAI_API_KEY, AWS_ACCESS_KEY_ID, etc.) and avoids shell-quoting hazards.
    """
    return bool(KEY_NAME_RE.match(name))


def normalize_name(name: str) -> str:
    """Uppercase + replace dashes/spaces with underscores. Caller still has
    to pass the result through ``is_valid_name`` — this just nudges in the
    right direction for sloppy CLI input."""
    return re.sub(r"[-\s]+", "_", name.strip()).upper()


# ---------- Read ----------

def load() -> dict[str, str]:
    """Return {KEY: value} from the env file, or {} if no file exists."""
    if not ENV_FILE.exists():
        return {}
    out: dict[str, str] = {}
    text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip()
        value = _unquote(value.strip())
        if is_valid_name(name):
            out[name] = value
    return out


def names() -> list[str]:
    """Sorted list of key names (no values)."""
    return sorted(load().keys())


def get(name: str) -> Optional[str]:
    """Return the value of ``name`` or ``None`` if absent."""
    return load().get(name)


def has(name: str) -> bool:
    return name in load()


# ---------- Write ----------

def put(name: str, value: str) -> None:
    """Atomically set ``name`` to ``value``. Overwrites existing entry."""
    if not is_valid_name(name):
        raise ValueError(
            f"invalid key name {name!r}: must match {KEY_NAME_RE.pattern}"
        )
    if name in RESERVED_ENV_VARS:
        raise ValueError(
            f"refusing to store reserved env var {name!r} "
            f"(would clobber shell / loader behaviour). "
            f"Reserved: {', '.join(sorted(RESERVED_ENV_VARS))}"
        )
    if "\n" in value or "\r" in value:
        # A value with a newline would silently truncate when sourced.
        raise ValueError("key value must not contain newlines")
    current = load()
    current[name] = value
    _atomic_rewrite(current)
    _touch_meta(name, last_added=_now_iso())


def remove(name: str) -> bool:
    """Delete ``name``. Returns True if it existed."""
    current = load()
    if name not in current:
        return False
    del current[name]
    _atomic_rewrite(current)
    _drop_meta(name)
    return True


# ---------- Internals ----------

def _atomic_rewrite(entries: dict[str, str]) -> None:
    ensure_root()
    tmp = ENV_FILE.with_suffix(".tmp")
    lines = [
        "# schatztruhe — central key store. DO NOT commit to git.",
        "# Source via: set -a && . ~/.schatztruhe/env && set +a",
        "",
    ]
    for k in sorted(entries):
        lines.append(f"{k}={_quote(entries[k])}")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # chmod the tmp BEFORE the rename so the in-place file is never world-readable.
    os.chmod(tmp, 0o600)
    tmp.replace(ENV_FILE)


def _quote(value: str) -> str:
    """Wrap value in single quotes if it contains shell-special characters.

    Single quotes in the value are escaped as ``'\\''`` per POSIX convention.
    Simple values (alphanumerics + a handful of safe punctuation) pass through
    unquoted to keep the file human-friendly.
    """
    if value == "":
        return "''"
    safe = re.match(r"^[A-Za-z0-9_./@:+=,-]+$", value)
    if safe:
        return value
    escaped = value.replace("'", r"'\''")
    return f"'{escaped}'"


def _unquote(value: str) -> str:
    """Inverse of ``_quote``. Handles both forms (raw and single-quoted)."""
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        inner = value[1:-1]
        # Reverse the POSIX escape: '\'' → '
        return inner.replace(r"'\''", "'")
    return value


# ---------- Metadata sidecar ----------

def _read_meta() -> dict:
    if not META_FILE.exists():
        return {}
    text = META_FILE.read_text(encoding="utf-8", errors="replace")
    out: dict = {}
    current: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            out[current] = {}
            continue
        if current is None or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
            # Strip outer quotes AND reverse the `\"` escape that _write_meta
            # applies on the write side. Without this reverse, descriptions
            # containing literal `"` round-trip as `\"` (silent corruption).
            # Caught in adversarial review (HIGH-2) 2026-05-31.
            v = v[1:-1].replace(r'\"', '"')
        out[current][k] = v
    return out


def _write_meta(data: dict) -> None:
    ensure_root()
    tmp = META_FILE.with_suffix(".tmp")
    lines = ["# schatztruhe per-key metadata. Optional; safe to delete.", ""]
    for name in sorted(data):
        block = data[name]
        if not block:
            continue
        lines.append(f"[{name}]")
        for k in sorted(block):
            v = str(block[k])
            # Quote anything that isn't pure ASCII letters / digits / dashes.
            if re.match(r"^[A-Za-z0-9._:T-]+$", v):
                lines.append(f"{k} = {v}")
            else:
                escaped = v.replace('"', r'\"')
                lines.append(f'{k} = "{escaped}"')
        lines.append("")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(META_FILE)


def _touch_meta(name: str, **fields) -> None:
    data = _read_meta()
    if name not in data:
        data[name] = {}
    data[name].update(fields)
    _write_meta(data)


def _drop_meta(name: str) -> None:
    data = _read_meta()
    if name in data:
        del data[name]
        _write_meta(data)


def meta_for(name: str) -> dict:
    """Per-key metadata, or {} if none recorded."""
    return _read_meta().get(name, {})


def set_meta(name: str, **fields) -> None:
    """Public helper for callers that want to record metadata (provider hints,
    test results, etc.) without going through ``put``."""
    _touch_meta(name, **fields)


# ---------- Helpers ----------

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
