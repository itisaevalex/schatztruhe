"""
Providers — declarative per-API plugin loader + validator + test runner.

Each provider is a YAML file under ``providers/`` (repo-bundled) or
``~/.schatztruhe/providers/`` (user overrides, shadows bundled). Schema:

    provider: openai
    env_vars: [OPENAI_API_KEY]
    test:
      url: https://api.openai.com/v1/models
      method: GET
      expect_status: 200
      auth_header: "Authorization: Bearer {key}"
    signup_url: https://platform.openai.com/api-keys
    key_format: '^sk-[A-Za-z0-9_-]{20,}$'

YAML parsing is done with a tiny inline parser — the subset of YAML we use
here is small enough (no anchors, no flow style, simple mappings + lists +
strings) that pulling in PyYAML for every install would be overkill. If a
future provider needs richer YAML, swap this for ``import yaml``.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import store


# Where bundled providers live (sibling of the lib/ directory).
BUNDLED_DIR = Path(__file__).resolve().parent.parent / "providers"


@dataclass
class Provider:
    name: str
    env_vars: list[str] = field(default_factory=list)
    signup_url: str = ""
    key_format: str = ""
    test_url: str = ""
    test_method: str = "GET"
    test_expect_status: int = 200
    test_auth_header: str = ""  # "Authorization: Bearer {key}"

    def matches_env_var(self, name: str) -> bool:
        return name in self.env_vars

    def validate_format(self, value: str) -> tuple[bool, str]:
        """Cheap regex check on the key shape. Returns (ok, msg).

        Empty ``key_format`` = always ok (provider declined to specify shape).
        """
        if not self.key_format:
            return True, "no key_format declared"
        if re.match(self.key_format, value):
            return True, "format ok"
        return False, f"value does not match key_format pattern {self.key_format!r}"

    def test_key(self, value: str, *, timeout: float = 10.0) -> tuple[bool, str]:
        """Run the provider's smoke test. Returns (ok, msg).

        Empty ``test_url`` = test skipped (provider declined to ship one).
        Network errors are returned as test failures, not raised.
        """
        if not self.test_url:
            return True, "no test declared"
        req = urllib.request.Request(self.test_url, method=self.test_method)
        if self.test_auth_header:
            h_name, _, h_value = self.test_auth_header.partition(":")
            req.add_header(h_name.strip(), h_value.strip().format(key=value))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = resp.getcode()
                if code == self.test_expect_status:
                    return True, f"HTTP {code} ok"
                return False, f"HTTP {code} (expected {self.test_expect_status})"
        except urllib.error.HTTPError as e:
            if e.code == self.test_expect_status:
                return True, f"HTTP {e.code} ok"
            return False, f"HTTP {e.code}: {e.reason}"
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return False, f"network error: {e}"


# ---------- Loading ----------

def load_all() -> dict[str, Provider]:
    """Return {provider_name: Provider} from bundled + user dirs.

    User-dir entries shadow bundled ones by provider name.
    """
    out: dict[str, Provider] = {}
    for d in (BUNDLED_DIR, store.USER_PROVIDERS_DIR):
        if not d.exists():
            continue
        for path in sorted(d.glob("*.yaml")):
            p = _parse_yaml(path)
            if p is not None:
                out[p.name] = p
    return out


def find_for_env_var(name: str) -> Optional[Provider]:
    """Look up the provider that owns a given env var name (e.g.
    ``OPENAI_API_KEY`` → openai provider). Used by `schatz describe` to
    surface "how to use this key"."""
    for p in load_all().values():
        if p.matches_env_var(name):
            return p
    return None


# ---------- Tiny YAML parser ----------

def _parse_yaml(path: Path) -> Optional[Provider]:
    """Parse the subset of YAML we use for provider definitions.

    Recognised: top-level scalar mappings, nested ``test:`` block, ``env_vars``
    as flow-style list (``[A, B]``). Anything else is ignored. Returns ``None``
    on malformed files (best-effort — bad YAML must not break the CLI).
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    top: dict[str, str] = {}
    test_block: dict[str, str] = {}
    in_test = False

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("  ") and in_test:
            k, _, v = line.strip().partition(":")
            test_block[k.strip()] = _strip_quotes(v.strip())
            continue
        if not line.startswith(" "):
            in_test = False
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        if k == "test" and not v:
            in_test = True
            continue
        top[k] = _strip_quotes(v)

    name = top.get("provider", "").strip()
    if not name:
        return None
    env_vars = _parse_flow_list(top.get("env_vars", ""))
    return Provider(
        name=name,
        env_vars=env_vars,
        signup_url=top.get("signup_url", ""),
        key_format=top.get("key_format", ""),
        test_url=test_block.get("url", ""),
        test_method=test_block.get("method", "GET").upper(),
        test_expect_status=int(test_block.get("expect_status", "200") or "200"),
        test_auth_header=test_block.get("auth_header", ""),
    )


def _strip_quotes(v: str) -> str:
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def _parse_flow_list(v: str) -> list[str]:
    """Parse ``[A, B, C]`` flow-style list. Returns [] on anything malformed."""
    v = v.strip()
    if not (v.startswith("[") and v.endswith("]")):
        return []
    inner = v[1:-1].strip()
    if not inner:
        return []
    return [_strip_quotes(x.strip()) for x in inner.split(",") if x.strip()]
