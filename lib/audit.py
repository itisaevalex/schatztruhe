"""
Audit — append-only log of every state-changing or value-exposing operation.

Logged: ``add``, ``remove``, ``reveal``, ``import``, ``test``, ``request``,
``run`` (knowing what commands got the injected env is useful).
NOT logged: ``list``, ``has``, ``describe`` — high-frequency discovery
operations that don't expose values and aren't worth tracking.

Format: one JSON object per line, written via ``open(..., 'a')`` for atomic
appends. Never raises — audit failures must not break the operation being
audited.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from . import store


def log(event: str, **fields) -> None:
    """Append one structured line to ``~/.schatztruhe/audit.jsonl``.

    ``event`` is the operation name (e.g. ``"add"``, ``"reveal"``). ``fields``
    are caller-provided context: ``name``, ``reason``, ``provider``,
    ``caller``, etc. Values themselves are NEVER logged — only key names,
    sources, and outcomes.
    """
    try:
        store.ensure_root()
        entry = {"ts": _now_iso(), "event": event, **fields}
        with store.AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        # Tighten perms on first write.
        try:
            os.chmod(store.AUDIT_FILE, 0o600)
        except OSError:
            pass
    except OSError:
        # Audit must never raise — operation continues without a log line.
        pass


def tail(n: int = 50) -> list[dict]:
    """Return the last ``n`` audit entries, oldest first."""
    if not store.AUDIT_FILE.exists():
        return []
    lines = store.AUDIT_FILE.read_text(
        encoding="utf-8", errors="replace"
    ).splitlines()
    out = []
    for raw in lines[-n:]:
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
