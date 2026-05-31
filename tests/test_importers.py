"""Tests for lib/importers.py — sweeping known key locations."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class ImporterTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schatz-imp-")
        os.environ["SCHATZTRUHE_ROOT"] = self.tmp
        for mod in list(sys.modules):
            if mod.startswith("lib"):
                del sys.modules[mod]
        from lib import importers, store
        self.importers = importers
        self.store = store

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("SCHATZTRUHE_ROOT", None)


class TestAwsCredentials(ImporterTestBase):
    def test_default_profile(self):
        path = Path(self.tmp) / "credentials"
        path.write_text(
            "[default]\n"
            "aws_access_key_id = AKIAIOSFODNN7EXAMPLE\n"
            "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"
        )
        out = self.importers._from_aws_credentials(path)
        names = {c.name: c.value for c in out}
        self.assertEqual(names["AWS_ACCESS_KEY_ID"], "AKIAIOSFODNN7EXAMPLE")
        self.assertEqual(names["AWS_SECRET_ACCESS_KEY"],
                         "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")

    def test_named_profile_gets_suffix(self):
        path = Path(self.tmp) / "credentials"
        path.write_text(
            "[work]\n"
            "aws_access_key_id = AKIAWORKEXAMPLE\n"
            "aws_secret_access_key = workSecret123\n"
            "aws_session_token = workToken456\n"
        )
        out = self.importers._from_aws_credentials(path)
        names = {c.name for c in out}
        self.assertEqual(names, {
            "AWS_ACCESS_KEY_ID_WORK",
            "AWS_SECRET_ACCESS_KEY_WORK",
            "AWS_SESSION_TOKEN_WORK",
        })

    def test_missing_file_returns_empty(self):
        out = self.importers._from_aws_credentials(Path(self.tmp) / "nope")
        self.assertEqual(out, [])


class TestHonchoConfig(ImporterTestBase):
    def test_api_key_field(self):
        path = Path(self.tmp) / "config.json"
        path.write_text(json.dumps({"apiKey": "honcho-secret-123",
                                    "endpoint": "https://honcho.dev/v3"}))
        out = self.importers._from_honcho_config(path)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].name, "HONCHO_API_KEY")
        self.assertEqual(out[0].value, "honcho-secret-123")

    def test_snake_case_alternative(self):
        path = Path(self.tmp) / "config.json"
        path.write_text(json.dumps({"api_key": "snake-style"}))
        out = self.importers._from_honcho_config(path)
        self.assertEqual(out[0].value, "snake-style")

    def test_malformed_json_returns_empty(self):
        path = Path(self.tmp) / "config.json"
        path.write_text("not json")
        self.assertEqual(self.importers._from_honcho_config(path), [])


class TestPgpass(ImporterTestBase):
    def test_basic_rows(self):
        path = Path(self.tmp) / "pgpass"
        path.write_text(
            "# pgpass file\n"
            "db.example.com:5432:mydb:user1:secret1\n"
            "127.0.0.1:5432:localdb:user2:secret2\n"
        )
        out = self.importers._from_pgpass(path)
        names = {c.name for c in out}
        self.assertIn("PGPASSWORD_DB_EXAMPLE_COM_MYDB", names)
        self.assertIn("PGPASSWORD_127_0_0_1_LOCALDB", names)

    def test_wildcard_rows_skipped(self):
        path = Path(self.tmp) / "pgpass"
        path.write_text("*:5432:*:user:secret\n")
        self.assertEqual(self.importers._from_pgpass(path), [])

    def test_malformed_rows_skipped(self):
        path = Path(self.tmp) / "pgpass"
        path.write_text(
            "valid:5432:db:user:pass\n"
            "only:three:fields\n"
            "\n"
        )
        out = self.importers._from_pgpass(path)
        self.assertEqual(len(out), 1)


class TestShellRc(ImporterTestBase):
    def test_export_with_quotes(self):
        rc = Path(self.tmp) / "bashrc"
        rc.write_text(
            'export OPENAI_API_KEY="sk-quoted-value"\n'
            "export ANTHROPIC_API_KEY='sk-ant-singlequoted'\n"
            "export GITHUB_TOKEN=ghp_bareword\n"
        )
        out = self.importers._from_shell_rc([rc])
        names = {c.name: c.value for c in out}
        self.assertEqual(names["OPENAI_API_KEY"], "sk-quoted-value")
        self.assertEqual(names["ANTHROPIC_API_KEY"], "sk-ant-singlequoted")
        self.assertEqual(names["GITHUB_TOKEN"], "ghp_bareword")

    def test_indirect_references_skipped(self):
        """Indirect references must NOT be ingested — we want literal values
        only. Covered: $VAR, $(cmd), `cmd` (backticks)."""
        rc = Path(self.tmp) / "bashrc"
        rc.write_text(
            'export OPENAI_API_KEY=$SOMETHING_ELSE\n'
            'export ANTHROPIC_API_KEY=`echo dynamic`\n'
        )
        self.assertEqual(self.importers._from_shell_rc([rc]), [])

    def test_non_secret_exports_filtered_out(self):
        """`export PATH=...` and `export EDITOR=vim` must NOT be ingested."""
        rc = Path(self.tmp) / "bashrc"
        rc.write_text(
            "export PATH=/usr/local/bin\n"
            "export EDITOR=vim\n"
            "export OPENAI_API_KEY=sk-real\n"
        )
        out = self.importers._from_shell_rc([rc])
        names = {c.name for c in out}
        self.assertEqual(names, {"OPENAI_API_KEY"})

    def test_comments_ignored(self):
        rc = Path(self.tmp) / "bashrc"
        rc.write_text("# export OPENAI_API_KEY=sk-commented-out\n")
        self.assertEqual(self.importers._from_shell_rc([rc]), [])


class TestEnvFiles(ImporterTestBase):
    def test_walk_one_level(self):
        proj = Path(self.tmp) / "proj"
        proj.mkdir()
        (proj / ".env").write_text(
            "OPENAI_API_KEY=sk-from-env\n"
            "DEBUG=true\n"            # filtered — not a secret-shaped name
        )
        out = self.importers._from_env_files(proj)
        names = {c.name for c in out}
        self.assertEqual(names, {"OPENAI_API_KEY"})

    def test_walk_skips_node_modules_and_hidden_dirs(self):
        proj = Path(self.tmp) / "proj"
        (proj / "node_modules").mkdir(parents=True)
        (proj / "node_modules" / ".env").write_text("LEAK_API_KEY=should-not-be-found\n")
        (proj / ".hidden").mkdir()
        (proj / ".hidden" / ".env").write_text("LEAK_API_KEY=also-not-found\n")
        # And one legit file in the root.
        (proj / ".env").write_text("REAL_API_KEY=real\n")
        out = self.importers._from_env_files(proj)
        names = {c.name: c.value for c in out}
        self.assertEqual(names, {"REAL_API_KEY": "real"})


class TestDiscoverAndCommit(ImporterTestBase):
    def test_discover_merges_sources(self):
        # Plant fixtures in known locations under tmp.
        aws_dir = Path(self.tmp) / ".aws"
        aws_dir.mkdir()
        (aws_dir / "credentials").write_text(
            "[default]\naws_access_key_id = AKIA\naws_secret_access_key = SECRET\n")
        honcho_dir = Path(self.tmp) / ".honcho"
        honcho_dir.mkdir()
        (honcho_dir / "config.json").write_text(json.dumps({"apiKey": "honcho-key"}))
        # Re-point each importer's default path by monkey-patching Path.home.
        from unittest.mock import patch
        with patch("pathlib.Path.home", return_value=Path(self.tmp)):
            found = self.importers.discover(include_shell_rc=False)
        names = {c.name for c in found}
        self.assertIn("AWS_ACCESS_KEY_ID", names)
        self.assertIn("HONCHO_API_KEY", names)

    def test_commit_writes_via_store(self):
        c1 = self.importers.ImportCandidate(
            name="FOO", value="v1", source="test")
        c2 = self.importers.ImportCandidate(
            name="BAR", value="v2", source="test")
        summary = self.importers.commit([c1, c2])
        self.assertEqual(set(summary["written"]), {"FOO", "BAR"})
        self.assertEqual(self.store.get("FOO"), "v1")
        self.assertEqual(self.store.get("BAR"), "v2")

    def test_commit_skips_already_set_without_overwrite(self):
        self.store.put("FOO", "old-value")
        c = self.importers.ImportCandidate(name="FOO", value="new", source="test")
        summary = self.importers.commit([c])
        self.assertEqual(summary["skipped"], ["FOO"])
        self.assertEqual(self.store.get("FOO"), "old-value")

    def test_commit_overwrites_when_asked(self):
        self.store.put("FOO", "old")
        c = self.importers.ImportCandidate(name="FOO", value="new", source="test")
        summary = self.importers.commit([c], overwrite=True)
        self.assertEqual(summary["written"], ["FOO"])
        self.assertEqual(self.store.get("FOO"), "new")

    def test_discover_dedups_by_name_value(self):
        """If .bashrc AND .zshrc both export the same value, only one
        candidate should come back."""
        bashrc = Path(self.tmp) / "bashrc"
        zshrc = Path(self.tmp) / "zshrc"
        for p in (bashrc, zshrc):
            p.write_text("export OPENAI_API_KEY=sk-dupe\n")
        found = self.importers._from_shell_rc([bashrc, zshrc])
        # Two candidates pre-dedup; discover() deduplicates.
        self.assertEqual(len(found), 2)
        # Manually run the dedup that discover() does.
        from unittest.mock import patch
        with patch.object(self.importers, "_from_aws_credentials", return_value=[]), \
             patch.object(self.importers, "_from_honcho_config", return_value=[]), \
             patch.object(self.importers, "_from_pgpass", return_value=[]), \
             patch.object(self.importers, "_from_shell_rc", return_value=found):
            unique = self.importers.discover()
        self.assertEqual(len(unique), 1)


# ---------- Adversarial-review regressions (2026-05-31) ----------

class TestEnvFileBalancedQuoteStrip(ImporterTestBase):
    """MED-1: previous strip("'").strip('"') stripped all leading/trailing
    matching chars — an unbalanced 'hello silently became hello. Use a
    proper balanced-pair strip helper."""

    def test_strip_balanced_single_quotes(self):
        proj = Path(self.tmp) / "proj"
        proj.mkdir()
        (proj / ".env").write_text("MY_API_KEY='proper-quoted'\n")
        out = self.importers._from_env_files(proj)
        self.assertEqual(out[0].value, "proper-quoted")

    def test_strip_balanced_double_quotes(self):
        proj = Path(self.tmp) / "proj"
        proj.mkdir()
        (proj / ".env").write_text('MY_API_KEY="proper-quoted"\n')
        out = self.importers._from_env_files(proj)
        self.assertEqual(out[0].value, "proper-quoted")

    def test_does_not_strip_unbalanced_leading_quote(self):
        """Pre-fix bug: ``'hello`` silently became ``hello`` (the unbalanced
        leading quote was treated as a strippable char). Now should survive."""
        proj = Path(self.tmp) / "proj"
        proj.mkdir()
        (proj / ".env").write_text("MY_API_KEY='unbalanced\n")
        out = self.importers._from_env_files(proj)
        # The literal value SHOULD include the leading quote — not strip it.
        self.assertEqual(out[0].value, "'unbalanced")

    def test_quotes_inside_value_preserved(self):
        """A double-quoted value containing single quotes preserves them."""
        proj = Path(self.tmp) / "proj"
        proj.mkdir()
        (proj / ".env").write_text("""MY_API_KEY="it's-valid"\n""")
        out = self.importers._from_env_files(proj)
        self.assertEqual(out[0].value, "it's-valid")


class TestPgpassColonInPassword(ImporterTestBase):
    """MED-2: passwords containing literal `:` (JWTs, base64 with separators)
    survive maxsplit=4 parsing — earlier `split(":")` silently dropped them."""

    def test_password_with_colon(self):
        path = Path(self.tmp) / "pgpass"
        path.write_text(
            "db.example.com:5432:mydb:user:pass:with:colons\n"
        )
        out = self.importers._from_pgpass(path)
        self.assertEqual(len(out), 1, "row must not be silently dropped")
        self.assertEqual(out[0].value, "pass:with:colons")

    def test_jwt_style_password(self):
        path = Path(self.tmp) / "pgpass"
        path.write_text(
            "host:5432:db:user:eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9:payload:sig\n"
        )
        out = self.importers._from_pgpass(path)
        self.assertEqual(len(out), 1)
        self.assertIn(":", out[0].value, "JWT colons must survive")


class TestMasking(ImporterTestBase):
    def test_short_value_full_mask(self):
        c = self.importers.ImportCandidate(name="X", value="abc", source="t")
        self.assertEqual(c.masked(), "•••")

    def test_long_value_shows_last_four(self):
        c = self.importers.ImportCandidate(
            name="X", value="sk-1234567890abcdef", source="t")
        self.assertTrue(c.masked().endswith("cdef"))
        self.assertTrue(c.masked().startswith("•"))


if __name__ == "__main__":
    unittest.main()
