"""Tests for lib/providers.py — YAML parser + validator + mocked HTTP test."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class ProviderTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schatz-prov-")
        os.environ["SCHATZTRUHE_ROOT"] = self.tmp
        for mod in list(sys.modules):
            if mod.startswith("lib"):
                del sys.modules[mod]
        from lib import providers, store
        self.providers = providers
        self.store = store

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("SCHATZTRUHE_ROOT", None)


class TestBundledProvidersLoadable(ProviderTestBase):
    """The 7 v0 providers must all parse + have the required fields."""

    EXPECTED = {"openai", "anthropic", "github", "aws",
                "brightdata", "resend", "firecrawl"}

    def test_all_seven_present(self):
        loaded = self.providers.load_all()
        self.assertEqual(set(loaded.keys()), self.EXPECTED,
                         f"missing/extra providers: {set(loaded.keys()) ^ self.EXPECTED}")

    def test_every_provider_has_env_vars(self):
        for name, p in self.providers.load_all().items():
            self.assertTrue(p.env_vars,
                            f"{name} must declare at least one env_var")

    def test_every_provider_has_signup_url(self):
        for name, p in self.providers.load_all().items():
            self.assertTrue(p.signup_url.startswith("http"),
                            f"{name} signup_url must be a URL, got {p.signup_url!r}")

    def test_providers_with_test_block_have_auth_header(self):
        for name, p in self.providers.load_all().items():
            if p.test_url:
                self.assertTrue(p.test_auth_header,
                                f"{name} declares a test url but no auth_header")


class TestYamlParser(ProviderTestBase):
    def _write_provider(self, filename: str, content: str) -> Path:
        p = self.store.USER_PROVIDERS_DIR
        p.mkdir(parents=True, exist_ok=True)
        path = p / filename
        path.write_text(content)
        return path

    def test_user_provider_shadows_bundled(self):
        """A user-dir provider with the same name as a bundled one wins."""
        self._write_provider("openai.yaml",
                             "provider: openai\nsignup_url: https://override/\n")
        loaded = self.providers.load_all()
        self.assertEqual(loaded["openai"].signup_url, "https://override/")

    def test_minimal_provider(self):
        self._write_provider("minimal.yaml", "provider: minimal\n")
        loaded = self.providers.load_all()
        self.assertIn("minimal", loaded)
        self.assertEqual(loaded["minimal"].env_vars, [])

    def test_malformed_yaml_silently_skipped(self):
        """Bad YAML must NOT crash the CLI — provider just doesn't load."""
        self._write_provider("bad.yaml", "this is not yaml at all just text")
        # Should not raise.
        loaded = self.providers.load_all()
        self.assertNotIn("bad", loaded)

    def test_flow_style_env_vars(self):
        self._write_provider("multi.yaml",
                             "provider: multi\nenv_vars: [FOO_KEY, BAR_KEY, BAZ_KEY]\n")
        loaded = self.providers.load_all()
        self.assertEqual(loaded["multi"].env_vars, ["FOO_KEY", "BAR_KEY", "BAZ_KEY"])

    def test_test_block_parsed(self):
        self._write_provider("withtest.yaml",
                             "provider: withtest\n"
                             "test:\n"
                             "  url: https://example.com/health\n"
                             "  method: POST\n"
                             "  expect_status: 201\n"
                             "  auth_header: 'X-Key: {key}'\n")
        p = self.providers.load_all()["withtest"]
        self.assertEqual(p.test_url, "https://example.com/health")
        self.assertEqual(p.test_method, "POST")
        self.assertEqual(p.test_expect_status, 201)
        self.assertEqual(p.test_auth_header, "X-Key: {key}")


class TestValidateFormat(ProviderTestBase):
    def test_format_match(self):
        p = self.providers.Provider(name="x", key_format=r"^sk-[a-z]+$")
        ok, _ = p.validate_format("sk-abc")
        self.assertTrue(ok)

    def test_format_mismatch(self):
        p = self.providers.Provider(name="x", key_format=r"^sk-[a-z]+$")
        ok, msg = p.validate_format("invalid")
        self.assertFalse(ok)
        self.assertIn("key_format", msg)

    def test_empty_format_always_ok(self):
        p = self.providers.Provider(name="x", key_format="")
        ok, _ = p.validate_format("anything")
        self.assertTrue(ok)


class TestKeyTest(ProviderTestBase):
    """HTTP test runner — all network calls are mocked."""

    def test_no_test_url_is_skipped(self):
        p = self.providers.Provider(name="x", test_url="")
        ok, msg = p.test_key("anykey")
        self.assertTrue(ok)
        self.assertIn("no test", msg)

    def test_http_success_returns_ok(self):
        p = self.providers.Provider(
            name="x", test_url="https://api.example/check",
            test_expect_status=200,
            test_auth_header="Authorization: Bearer {key}",
        )
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            ok, msg = p.test_key("the-key")
        self.assertTrue(ok)
        self.assertIn("200", msg)

    def test_http_wrong_status_returns_fail(self):
        p = self.providers.Provider(
            name="x", test_url="https://api.example/check",
            test_expect_status=200,
        )
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 401
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_resp):
            ok, msg = p.test_key("bad-key")
        self.assertFalse(ok)
        self.assertIn("401", msg)

    def test_http_error_returns_fail_not_raise(self):
        p = self.providers.Provider(
            name="x", test_url="https://api.example/check",
            test_expect_status=200,
        )
        err = urllib.error.HTTPError(
            url="https://api.example/check", code=403,
            msg="Forbidden", hdrs=None, fp=None,
        )
        with patch("urllib.request.urlopen", side_effect=err):
            ok, msg = p.test_key("bad")
        self.assertFalse(ok)
        self.assertIn("403", msg)

    def test_http_404_with_expect_status_404_is_ok(self):
        """Some providers respond 404 to GET /v1/api-keys for auth check."""
        p = self.providers.Provider(
            name="x", test_url="https://api.example/x",
            test_expect_status=404,
        )
        err = urllib.error.HTTPError(
            url="https://api.example/x", code=404,
            msg="Not Found", hdrs=None, fp=None,
        )
        with patch("urllib.request.urlopen", side_effect=err):
            ok, _ = p.test_key("k")
        self.assertTrue(ok)

    def test_network_error_returns_fail_not_raise(self):
        p = self.providers.Provider(
            name="x", test_url="https://api.example/x",
        )
        with patch("urllib.request.urlopen",
                   side_effect=urllib.error.URLError("nodename nor servname")):
            ok, msg = p.test_key("k")
        self.assertFalse(ok)
        self.assertIn("network error", msg)


class TestEnvVarLookup(ProviderTestBase):
    def test_find_for_env_var_known(self):
        p = self.providers.find_for_env_var("OPENAI_API_KEY")
        self.assertIsNotNone(p)
        self.assertEqual(p.name, "openai")

    def test_find_for_env_var_unknown(self):
        self.assertIsNone(self.providers.find_for_env_var("RANDOM_UNKNOWN_KEY"))


if __name__ == "__main__":
    unittest.main()
