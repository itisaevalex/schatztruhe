"""
Importers — sweep existing key locations into schatztruhe.

Five sources covered in v0:

  1. ``~/.aws/credentials`` — INI-style; profile sections → AWS_ACCESS_KEY_ID_<profile>,
     AWS_SECRET_ACCESS_KEY_<profile>, AWS_SESSION_TOKEN_<profile>.
  2. ``~/.honcho/config.json`` — JSON with an ``apiKey`` field → HONCHO_API_KEY.
  3. ``~/.pgpass`` — colon-separated host:port:db:user:password → one entry
     per row, named PGPASSWORD_<host>_<db>.
  4. ``~/.bashrc`` / ``~/.zshrc`` — lines like ``export FOO_API_KEY=value`` →
     FOO_API_KEY=value. Only entries with ``_API_KEY``, ``_TOKEN``,
     ``_SECRET``, ``_PASSWORD`` are picked up — generic ``PATH`` etc. are
     ignored.
  5. ``.env`` files under user-supplied directories — KEY=value lines.
     Off by default; caller passes ``include_env_dirs=[...]``.

Two modes:
  - **dry-run** (default): returns a list of ``ImportCandidate`` records;
    nothing is written.
  - **commit**: writes via ``store.put`` for each candidate; audits each.

Caller is responsible for prompting the human between dry-run and commit
if they want a confirmation step.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from . import audit, store


# Reasonable allowlist for shell-export sweeping. Anything matching one of
# these substrings is considered "looks like a secret"; everything else is
# filtered out so we don't accidentally ingest PATH / PS1 / EDITOR etc.
SECRET_SUBSTRINGS = (
    "_API_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_PRIVATE_KEY",
    "_ACCESS_KEY",
    "_SIGNING_KEY",
    "_AUTH",
)

EXPORT_LINE_RE = re.compile(
    r"""
    ^\s*export\s+              # `export `
    ([A-Z][A-Z0-9_]+)          # KEY name
    =                          # equals
    (?:
        '([^']*)'              # single-quoted value
      | "([^"]*)"              # double-quoted value
      | ([^\s#]+)              # bare value (no spaces / no inline comment)
    )
    """,
    re.VERBOSE,
)


@dataclass
class ImportCandidate:
    """One key proposed for import."""
    name: str
    value: str
    source: str          # e.g. "~/.aws/credentials [profile=default]"
    note: str = ""       # optional human-readable extra detail

    def masked(self) -> str:
        """Render value as `••••XXXX` (last 4 chars only) for human review."""
        v = self.value
        if len(v) <= 4:
            return "•" * len(v)
        return "•" * (len(v) - 4) + v[-4:]


# ---------- Public API ----------

def discover(
    *,
    include_env_dirs: Optional[Iterable[Path]] = None,
    include_shell_rc: bool = True,
) -> list[ImportCandidate]:
    """Run every enabled importer and return the combined candidate list."""
    found: list[ImportCandidate] = []
    found.extend(_from_aws_credentials())
    found.extend(_from_honcho_config())
    found.extend(_from_pgpass())
    if include_shell_rc:
        found.extend(_from_shell_rc())
    if include_env_dirs:
        for d in include_env_dirs:
            found.extend(_from_env_files(d))
    # De-dup by (name, value): if .bashrc and .zshrc both export the same
    # value, only count it once.
    seen: set[tuple[str, str]] = set()
    deduped = []
    for c in found:
        key = (c.name, c.value)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(c)
    return deduped


def commit(candidates: list[ImportCandidate], *, overwrite: bool = False) -> dict:
    """Write each candidate via ``store.put``. Returns a summary dict.

    If ``overwrite`` is False (default), candidates whose name is already in
    the store are skipped — `schatz import --commit --overwrite` to force.
    """
    existing = set(store.names())
    written = []
    skipped = []
    errored = []
    for c in candidates:
        if c.name in existing and not overwrite:
            skipped.append(c.name)
            continue
        try:
            store.put(c.name, c.value)
            store.set_meta(c.name, source=c.source, imported=True)
            audit.log("import.add",
                      name=c.name, source=c.source, value_bytes=len(c.value))
            written.append(c.name)
        except (OSError, ValueError) as e:
            errored.append((c.name, str(e)))
    return {"written": written, "skipped": skipped, "errored": errored}


# ---------- Source: AWS credentials ----------

def _from_aws_credentials(path: Optional[Path] = None) -> list[ImportCandidate]:
    p = path or (Path.home() / ".aws" / "credentials")
    if not p.exists():
        return []
    out = []
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    current_profile: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current_profile = line[1:-1].strip()
            continue
        if current_profile is None or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip().lower()
        v = v.strip()
        if not v:
            continue
        suffix = "" if current_profile == "default" else "_" + _slug(current_profile)
        if k == "aws_access_key_id":
            out.append(ImportCandidate(
                name=f"AWS_ACCESS_KEY_ID{suffix}",
                value=v,
                source=f"~/.aws/credentials [{current_profile}]"))
        elif k == "aws_secret_access_key":
            out.append(ImportCandidate(
                name=f"AWS_SECRET_ACCESS_KEY{suffix}",
                value=v,
                source=f"~/.aws/credentials [{current_profile}]"))
        elif k == "aws_session_token":
            out.append(ImportCandidate(
                name=f"AWS_SESSION_TOKEN{suffix}",
                value=v,
                source=f"~/.aws/credentials [{current_profile}]"))
    return out


# ---------- Source: Honcho config ----------

def _from_honcho_config(path: Optional[Path] = None) -> list[ImportCandidate]:
    p = path or (Path.home() / ".honcho" / "config.json")
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    out = []
    # Honcho's config has had a few key shapes over time — try the obvious ones.
    for field, name in (("apiKey", "HONCHO_API_KEY"),
                        ("api_key", "HONCHO_API_KEY"),
                        ("token", "HONCHO_API_KEY")):
        if isinstance(data.get(field), str) and data[field]:
            out.append(ImportCandidate(
                name=name, value=data[field],
                source=f"~/.honcho/config.json [{field}]"))
            break
    return out


# ---------- Source: pgpass ----------

def _from_pgpass(path: Optional[Path] = None) -> list[ImportCandidate]:
    p = path or (Path.home() / ".pgpass")
    if not p.exists():
        return []
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # host:port:db:user:password
        # MED-2 (2026-05-31): use maxsplit=4 so passwords containing literal
        # `:` (e.g. JWTs, base64 with `:` separators) survive — earlier
        # `split(":")` silently dropped any row with >5 fields.
        parts = line.split(":", 4)
        if len(parts) != 5:
            continue
        host, _port, db, _user, password = parts
        if "*" in (host, db) or not password:
            continue
        name = f"PGPASSWORD_{_slug(host)}_{_slug(db)}"
        out.append(ImportCandidate(
            name=name, value=password,
            source=f"~/.pgpass [{host}/{db}]"))
    return out


# ---------- Source: shell rc files ----------

def _from_shell_rc(paths: Optional[Iterable[Path]] = None) -> list[ImportCandidate]:
    paths = list(paths) if paths else [
        Path.home() / ".bashrc",
        Path.home() / ".zshrc",
        Path.home() / ".bash_profile",
        Path.home() / ".profile",
    ]
    out = []
    for p in paths:
        if not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in text.splitlines():
            m = EXPORT_LINE_RE.match(raw)
            if not m:
                continue
            name = m.group(1)
            value = m.group(2) or m.group(3) or m.group(4) or ""
            if not value or value.startswith("$") or value.startswith("`"):
                # Skip indirect references: $VAR, $(cmd), and `cmd` subshells.
                # We want literal secret values only.
                continue
            if not any(sub in name for sub in SECRET_SUBSTRINGS):
                continue
            out.append(ImportCandidate(
                name=name, value=value,
                source=f"{_tilde(p)} [export]"))
    return out


# ---------- Source: .env files ----------

def _from_env_files(root: Path) -> list[ImportCandidate]:
    """Walk ``root`` for ``.env``-shaped files, max depth 2 to keep it fast."""
    if not root.exists() or not root.is_dir():
        return []
    out = []
    for path in _walk_env_files(root, max_depth=2):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            name, _, value = line.partition("=")
            name = name.strip()
            value = _strip_balanced_quotes(value.strip())
            if not store.is_valid_name(name):
                continue
            if not value or value.startswith("$"):
                continue
            if not any(sub in name for sub in SECRET_SUBSTRINGS):
                continue
            out.append(ImportCandidate(
                name=name, value=value,
                source=f"{_tilde(path)}"))
    return out


def _strip_balanced_quotes(v: str) -> str:
    """Strip a single matching pair of outer quotes if present.

    Earlier version used ``v.strip("'").strip('"')`` which strips ALL
    leading/trailing matching chars — an unbalanced ``'hello`` would silently
    become ``hello``. Caught in adversarial review (MED-1) 2026-05-31.
    """
    if len(v) >= 2 and (
        (v[0] == "'" and v[-1] == "'") or (v[0] == '"' and v[-1] == '"')
    ):
        return v[1:-1]
    return v


def _walk_env_files(root: Path, *, max_depth: int) -> Iterable[Path]:
    """Yield .env-shaped files under ``root`` up to ``max_depth`` deep."""
    def _walk(d: Path, depth: int):
        if depth > max_depth:
            return
        try:
            entries = list(d.iterdir())
        except OSError:
            return
        for e in entries:
            if e.is_file() and e.name in (".env", ".env.local", ".env.production"):
                yield e
            elif e.is_dir() and not e.name.startswith((".", "node_modules", "__pycache__")):
                yield from _walk(e, depth + 1)
    yield from _walk(root, 0)


# ---------- Helpers ----------

def _slug(s: str) -> str:
    """Uppercase + sanitize a string so it can be appended to an env-var name."""
    return re.sub(r"[^A-Z0-9_]+", "_", s.upper()).strip("_")


def _tilde(p: Path) -> str:
    """Render an absolute path as ``~/...`` for readability."""
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)
