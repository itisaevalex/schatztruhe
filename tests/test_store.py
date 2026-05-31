"""Tests for lib/store.py — env file ops, quoting, atomicity, metadata."""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class StoreTestBase(unittest.TestCase):
    """Re-imports lib modules into a fresh tempdir per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schatz-test-")
        os.environ["SCHATZTRUHE_ROOT"] = self.tmp
        for mod in list(sys.modules):
            if mod.startswith("lib"):
                del sys.modules[mod]
        from lib import store
        self.store = store

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("SCHATZTRUHE_ROOT", None)


class TestNameValidation(StoreTestBase):
    def test_valid_names(self):
        for name in ("OPENAI_API_KEY", "FOO", "A_1", "MY_TOKEN_123"):
            self.assertTrue(self.store.is_valid_name(name),
                            f"{name!r} should be valid")

    def test_invalid_names(self):
        for name in ("openai_api_key", "1FOO", "FOO-BAR", "FOO BAR",
                     "F", "FOO.BAR", "", "FOO;rm"):
            self.assertFalse(self.store.is_valid_name(name),
                             f"{name!r} should be rejected")

    def test_normalize_name_converts_dashes_and_spaces(self):
        self.assertEqual(self.store.normalize_name("openai-api-key"), "OPENAI_API_KEY")
        self.assertEqual(self.store.normalize_name(" my  token "), "MY_TOKEN")

    def test_normalize_then_valid(self):
        normalized = self.store.normalize_name("openai-api-key")
        self.assertTrue(self.store.is_valid_name(normalized))


class TestRoundTrip(StoreTestBase):
    def test_put_and_get(self):
        self.store.put("OPENAI_API_KEY", "sk-deadbeef1234567890abcdef")
        self.assertEqual(self.store.get("OPENAI_API_KEY"),
                         "sk-deadbeef1234567890abcdef")

    def test_put_overwrites(self):
        self.store.put("FOO", "v1")
        self.store.put("FOO", "v2")
        self.assertEqual(self.store.get("FOO"), "v2")

    def test_remove(self):
        self.store.put("FOO", "v1")
        self.assertTrue(self.store.remove("FOO"))
        self.assertFalse(self.store.has("FOO"))

    def test_remove_returns_false_when_absent(self):
        self.assertFalse(self.store.remove("NEVER_SET"))

    def test_has_and_names(self):
        self.store.put("BBB", "1")
        self.store.put("AAA", "2")
        self.assertEqual(self.store.names(), ["AAA", "BBB"])
        self.assertTrue(self.store.has("AAA"))
        self.assertFalse(self.store.has("ZZZ"))

    def test_get_missing_returns_none(self):
        self.assertIsNone(self.store.get("NEVER_SET"))


class TestQuoting(StoreTestBase):
    """Values with shell-special chars must survive a round trip AND be
    safe to source from bash. We verify the round trip here; bash-safety
    is tested via smoke."""

    def test_value_with_spaces(self):
        self.store.put("KEY", "value with spaces")
        self.assertEqual(self.store.get("KEY"), "value with spaces")

    def test_value_with_single_quote(self):
        self.store.put("KEY", "it's complicated")
        self.assertEqual(self.store.get("KEY"), "it's complicated")

    def test_value_with_double_quote(self):
        self.store.put("KEY", 'has "quotes"')
        self.assertEqual(self.store.get("KEY"), 'has "quotes"')

    def test_value_with_dollar_sign(self):
        self.store.put("KEY", "$NOT_EXPANDED")
        self.assertEqual(self.store.get("KEY"), "$NOT_EXPANDED")

    def test_value_with_equals_sign(self):
        self.store.put("KEY", "a=b=c")
        self.assertEqual(self.store.get("KEY"), "a=b=c")

    def test_empty_value(self):
        self.store.put("KEY", "")
        self.assertEqual(self.store.get("KEY"), "")

    def test_newline_in_value_rejected(self):
        with self.assertRaises(ValueError):
            self.store.put("KEY", "line1\nline2")

    def test_typical_api_keys_pass_through_unquoted(self):
        """Real-world keys (sk-..., ghp_..., etc.) shouldn't get wrapped
        in quotes — keeps the env file readable."""
        self.store.put("FOO", "sk-abc123-def456")
        text = self.store.ENV_FILE.read_text()
        self.assertIn("FOO=sk-abc123-def456", text)
        self.assertNotIn("FOO='sk-", text)


class TestPermissions(StoreTestBase):
    def test_env_file_chmod_600(self):
        self.store.put("KEY", "value")
        mode = stat.S_IMODE(os.stat(self.store.ENV_FILE).st_mode)
        self.assertEqual(mode, 0o600,
                         f"env file must be 0600, got {oct(mode)}")

    def test_root_dir_chmod_700(self):
        self.store.put("KEY", "value")
        mode = stat.S_IMODE(os.stat(self.store.ROOT).st_mode)
        self.assertEqual(mode, 0o700,
                         f"root dir must be 0700, got {oct(mode)}")


class TestAtomicity(StoreTestBase):
    def test_no_tmp_file_left_after_write(self):
        self.store.put("KEY", "value")
        tmp = self.store.ENV_FILE.with_suffix(".tmp")
        self.assertFalse(tmp.exists(),
                         "tmp file must be replaced atomically, not left behind")

    def test_write_is_replace_not_truncate(self):
        """Inode of env file changes on each write — proves we're using
        rename-style atomic write, not in-place truncate."""
        self.store.put("KEY", "v1")
        inode1 = os.stat(self.store.ENV_FILE).st_ino
        self.store.put("KEY", "v2")
        inode2 = os.stat(self.store.ENV_FILE).st_ino
        self.assertNotEqual(inode1, inode2,
                            "atomic rewrite must produce a new inode")


class TestMetadata(StoreTestBase):
    def test_meta_for_unknown_is_empty(self):
        self.assertEqual(self.store.meta_for("UNKNOWN"), {})

    def test_meta_set_and_read(self):
        self.store.put("FOO", "v1")
        self.store.set_meta("FOO", provider="openai", description="test key")
        meta = self.store.meta_for("FOO")
        self.assertEqual(meta.get("provider"), "openai")
        self.assertEqual(meta.get("description"), "test key")

    def test_put_records_last_added(self):
        self.store.put("FOO", "v1")
        meta = self.store.meta_for("FOO")
        self.assertIn("last_added", meta,
                      "put() must auto-stamp last_added")

    def test_remove_drops_meta(self):
        self.store.put("FOO", "v1")
        self.store.set_meta("FOO", description="x")
        self.store.remove("FOO")
        self.assertEqual(self.store.meta_for("FOO"), {})


# ---------- Adversarial-review regressions (2026-05-31) ----------

class TestReservedEnvVars(StoreTestBase):
    """HIGH-1: refuse to store names that would clobber shell / loader
    behaviour when the bashrc hook sources the file. is_valid_name's regex
    `^[A-Z][A-Z0-9_]{1,127}$` lets PATH, LD_PRELOAD, HOME, etc. through."""

    def test_put_refuses_path(self):
        with self.assertRaises(ValueError) as ctx:
            self.store.put("PATH", "/tmp/evil")
        self.assertIn("reserved", str(ctx.exception).lower())

    def test_put_refuses_ld_preload(self):
        with self.assertRaises(ValueError):
            self.store.put("LD_PRELOAD", "/tmp/lib.so")

    def test_put_refuses_bash_env(self):
        with self.assertRaises(ValueError):
            self.store.put("BASH_ENV", "/tmp/evil.sh")

    def test_put_refuses_schatztruhe_root(self):
        """Self-reference: storing SCHATZTRUHE_ROOT would redirect the store
        for the next process."""
        with self.assertRaises(ValueError):
            self.store.put("SCHATZTRUHE_ROOT", "/tmp/fake")

    def test_put_accepts_provider_keys(self):
        """The denylist must NOT reject legitimate API key names."""
        # These should all succeed.
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_TOKEN",
                     "AWS_ACCESS_KEY_ID", "RESEND_API_KEY",
                     "FIRECRAWL_API_KEY", "MY_CUSTOM_THING_TOKEN"):
            try:
                self.store.put(name, "test-value")
            except ValueError as e:
                self.fail(f"put({name!r}) was rejected: {e}")


class TestMetaQuoteRoundTrip(StoreTestBase):
    """HIGH-2: meta.toml descriptions containing `"` must round-trip
    cleanly. Earlier write escaped `"` → `\\"` but read didn't reverse it."""

    def test_description_with_double_quotes(self):
        self.store.put("FOO", "v1")
        self.store.set_meta("FOO", description='has "literal" quotes')
        meta = self.store.meta_for("FOO")
        self.assertEqual(meta["description"], 'has "literal" quotes',
                         "meta double-quotes must round-trip without backslash bleed")

    def test_description_with_mixed_specials(self):
        self.store.put("FOO", "v1")
        weird = 'multiple "quotes" and = signs in one'
        self.store.set_meta("FOO", description=weird)
        self.assertEqual(self.store.meta_for("FOO")["description"], weird)


class TestEmptyState(StoreTestBase):
    def test_load_empty_when_no_file(self):
        self.assertEqual(self.store.load(), {})
        self.assertEqual(self.store.names(), [])

    def test_load_ignores_comments_and_blanks(self):
        self.store.ensure_root()
        self.store.ENV_FILE.write_text(
            "# comment line\n"
            "\n"
            "FOO=bar\n"
            "  # indented comment\n"
            "BAZ=qux\n"
        )
        loaded = self.store.load()
        self.assertEqual(loaded, {"FOO": "bar", "BAZ": "qux"})

    def test_load_skips_invalid_names(self):
        """Lines like `lowercase=value` or `1NUMSTART=value` must be ignored
        — protects against accidentally surfacing junk that crept into the file."""
        self.store.ensure_root()
        self.store.ENV_FILE.write_text(
            "FOO=valid\n"
            "lowercase=skip\n"
            "1NUMSTART=skip\n"
            "BAR=valid\n"
        )
        self.assertEqual(set(self.store.load().keys()), {"FOO", "BAR"})


if __name__ == "__main__":
    unittest.main()
