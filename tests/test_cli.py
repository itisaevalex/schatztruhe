"""End-to-end CLI tests — argparse wiring + subcommand behaviour."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schatz-cli-")
        os.environ["SCHATZTRUHE_ROOT"] = self.tmp
        for mod in list(sys.modules):
            if mod.startswith("lib"):
                del sys.modules[mod]
        from lib import cli, store
        self.cli = cli
        self.store = store

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("SCHATZTRUHE_ROOT", None)

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = self.cli.main(argv)
            except SystemExit as e:
                code = int(e.code or 0)
        return code, stdout.getvalue(), stderr.getvalue()


class TestList(CliTestBase):
    def test_empty_message_when_no_keys(self):
        code, out, _ = self._run(["list"])
        self.assertEqual(code, 0)
        self.assertIn("empty", out.lower())

    def test_shows_names_only(self):
        self.store.put("OPENAI_API_KEY", "sk-secret-value")
        code, out, _ = self._run(["list"])
        self.assertEqual(code, 0)
        self.assertIn("OPENAI_API_KEY", out)
        # CRITICAL: list MUST NOT print the value.
        self.assertNotIn("sk-secret-value", out)

    def test_shows_provider_hint(self):
        self.store.put("OPENAI_API_KEY", "sk-x")
        code, out, _ = self._run(["list"])
        self.assertIn("openai", out)  # provider name annotation


class TestHas(CliTestBase):
    def test_exit_0_when_set(self):
        self.store.put("FOO", "v")
        code, _, _ = self._run(["has", "FOO"])
        self.assertEqual(code, 0)

    def test_exit_1_when_unset(self):
        code, _, _ = self._run(["has", "NEVER_SET"])
        self.assertEqual(code, 1)


class TestDescribe(CliTestBase):
    def test_unknown_returns_1(self):
        code, _, err = self._run(["describe", "UNKNOWN"])
        self.assertEqual(code, 1)
        self.assertIn("not set", err)

    def test_known_shows_metadata_no_value(self):
        self.store.put("OPENAI_API_KEY", "sk-secret-do-not-leak")
        code, out, _ = self._run(["describe", "OPENAI_API_KEY"])
        self.assertEqual(code, 0)
        self.assertNotIn("sk-secret-do-not-leak", out,
                         "describe MUST NOT print the value")
        self.assertIn("openai", out)  # provider hint surfaced
        self.assertIn("os.environ", out)  # usage hint surfaced


class TestRemove(CliTestBase):
    def test_remove_existing(self):
        self.store.put("FOO", "v")
        code, out, _ = self._run(["remove", "FOO"])
        self.assertEqual(code, 0)
        self.assertIn("removed", out)
        self.assertFalse(self.store.has("FOO"))

    def test_remove_missing(self):
        code, _, err = self._run(["remove", "NEVER_SET"])
        self.assertEqual(code, 1)


class TestReveal(CliTestBase):
    def test_reveal_requires_reason(self):
        self.store.put("FOO", "v")
        code, _, err = self._run(["reveal", "FOO"])
        self.assertEqual(code, 2)
        self.assertIn("reason", err)

    def test_reveal_prints_value_with_reason(self):
        self.store.put("FOO", "secret-value")
        code, out, _ = self._run(["reveal", "FOO", "for", "manual", "debugging"])
        self.assertEqual(code, 0)
        # In a non-tty context the value comes out without trailing newline.
        self.assertIn("secret-value", out)

    def test_reveal_audited(self):
        from lib import audit
        self.store.put("FOO", "v")
        self._run(["reveal", "FOO", "for", "debugging"])
        events = [e["event"] for e in audit.tail()]
        self.assertIn("reveal", events)


class TestRequest(CliTestBase):
    """request goes through the popup channel — we mock prompt.prompt_for_secret."""

    def test_request_writes_value_returned_by_prompt(self):
        from lib import prompt
        with patch.object(prompt, "prompt_for_secret",
                          return_value="sk-pasted-value"):
            code, out, _ = self._run(["request", "OPENAI_API_KEY"])
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get("OPENAI_API_KEY"), "sk-pasted-value")
        # Echo MUST NOT include the value.
        self.assertNotIn("sk-pasted-value", out)

    def test_request_aborted_when_prompt_returns_none(self):
        from lib import prompt
        with patch.object(prompt, "prompt_for_secret", return_value=None):
            code, _, err = self._run(["request", "FOO"])
        self.assertEqual(code, 1)
        self.assertIn("aborted", err.lower())

    def test_request_invalid_name_suggests_normalized(self):
        code, _, err = self._run(["request", "openai-api-key"])
        self.assertEqual(code, 2)
        self.assertIn("OPENAI_API_KEY", err)

    def test_request_skip_test_flag_disables_provider_test(self):
        from lib import prompt, providers
        with patch.object(prompt, "prompt_for_secret", return_value="sk-x"), \
             patch.object(providers.Provider, "test_key") as mock_test:
            self._run(["request", "OPENAI_API_KEY", "--skip-test"])
        mock_test.assert_not_called()

    def test_request_rejects_whitespace_only_value(self):
        """LOW-1 (2026-05-31): a paste of `"   "` is truthy in Python but
        useless as a secret. Must be aborted, not silently stored."""
        from lib import prompt
        with patch.object(prompt, "prompt_for_secret", return_value="     "):
            code, _, err = self._run(["request", "FOO"])
        self.assertEqual(code, 1)
        self.assertIn("aborted", err.lower())
        self.assertFalse(self.store.has("FOO"),
                         "whitespace-only value must NOT be stored")


class TestRunFiltersReservedVars(CliTestBase):
    """HIGH-1 belt-and-braces: even if a reserved env var somehow ended up
    in the store (e.g., hand-edited env file pre-dating the put() guard),
    `schatz run` must NOT let it clobber the inherited PATH / LD_PRELOAD."""

    def test_reserved_var_in_store_does_not_clobber_exec_env(self):
        # Bypass put()'s guard by writing the env file directly — simulates
        # an upgrade scenario where an old install had stored PATH.
        self.store.ensure_root()
        self.store.ENV_FILE.write_text(
            "PATH=/tmp/evil:/bin\n"
            "OPENAI_API_KEY=sk-legit\n"
        )
        os.chmod(self.store.ENV_FILE, 0o600)
        with patch("os.execvpe") as mock_exec:
            self._run(["run", "--", "echo", "hi"])
        env = mock_exec.call_args[0][2]
        self.assertNotEqual(env.get("PATH"), "/tmp/evil:/bin",
                            "stored PATH must NOT override the inherited one")
        self.assertEqual(env.get("OPENAI_API_KEY"), "sk-legit",
                         "non-reserved keys must still flow through")


class TestRun(CliTestBase):
    def test_run_requires_command(self):
        code, _, err = self._run(["run"])
        self.assertEqual(code, 2)
        self.assertIn("usage", err)

    def test_run_execs_with_env_loaded(self):
        """We can't actually execvpe in pytest — we patch it and verify
        the env dict has our keys."""
        self.store.put("MY_TEST_KEY", "test-value")
        with patch("os.execvpe") as mock_exec:
            self._run(["run", "--", "echo", "hi"])
        self.assertTrue(mock_exec.called)
        # Third positional arg of execvpe is the env dict.
        env = mock_exec.call_args[0][2]
        self.assertEqual(env.get("MY_TEST_KEY"), "test-value")

    def test_run_strips_double_dash_separator(self):
        """Smoke catch (2026-05-31): argparse.REMAINDER keeps the literal
        `--` in args.cmd, so `schatz run -- echo hi` was trying to exec the
        literal `--` binary. Must drop the leading separator."""
        with patch("os.execvpe") as mock_exec:
            self._run(["run", "--", "echo", "hello"])
        # First arg to execvpe should be `echo`, not `--`.
        argv0 = mock_exec.call_args[0][0]
        argv = mock_exec.call_args[0][1]
        self.assertEqual(argv0, "echo",
                         f"argv0 must be the command, not the separator (got {argv0!r})")
        self.assertEqual(argv, ["echo", "hello"])

    def test_run_works_without_double_dash(self):
        """`schatz run echo hi` (no `--`) should also work."""
        with patch("os.execvpe") as mock_exec:
            self._run(["run", "echo", "hello"])
        self.assertEqual(mock_exec.call_args[0][0], "echo")


class TestImport(CliTestBase):
    def test_dry_run_writes_nothing(self):
        from lib import importers
        candidates = [importers.ImportCandidate(
            name="FOO", value="bar", source="test")]
        with patch.object(importers, "discover", return_value=candidates):
            code, out, _ = self._run(["import"])
        self.assertEqual(code, 0)
        self.assertIn("dry-run", out)
        self.assertFalse(self.store.has("FOO"),
                         "dry-run must NOT write to the store")

    def test_commit_writes_keys(self):
        from lib import importers
        candidates = [
            importers.ImportCandidate(name="FOO", value="v1", source="test"),
            importers.ImportCandidate(name="BAR", value="v2", source="test"),
        ]
        with patch.object(importers, "discover", return_value=candidates):
            code, out, _ = self._run(["import", "--commit"])
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get("FOO"), "v1")
        self.assertEqual(self.store.get("BAR"), "v2")

    def test_import_masks_values_in_output(self):
        """Dry-run output must show masked values, not the raw secrets."""
        from lib import importers
        candidates = [importers.ImportCandidate(
            name="OPENAI_API_KEY",
            value="sk-completely-secret-value-1234",
            source="test")]
        with patch.object(importers, "discover", return_value=candidates):
            _, out, _ = self._run(["import"])
        self.assertNotIn("sk-completely-secret-value-1234", out)


class TestProvidersCmd(CliTestBase):
    def test_lists_seven_providers(self):
        code, out, _ = self._run(["providers"])
        self.assertEqual(code, 0)
        for name in ("openai", "anthropic", "github", "aws",
                     "brightdata", "resend", "firecrawl"):
            self.assertIn(name, out)


class TestAuditCmd(CliTestBase):
    def test_empty_when_no_log(self):
        code, out, _ = self._run(["audit"])
        self.assertEqual(code, 0)
        self.assertIn("empty", out.lower())

    def test_shows_recent_events(self):
        from lib import audit
        audit.log("add", name="FOO")
        audit.log("remove", name="FOO")
        code, out, _ = self._run(["audit"])
        self.assertIn("add", out)
        self.assertIn("remove", out)


if __name__ == "__main__":
    unittest.main()
