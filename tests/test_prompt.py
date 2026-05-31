"""Tests for lib/prompt.py — channel selection + tmux popup orchestration.

The actual masked-input reading is interactive and can't be unit-tested
without spawning a real tmux/zenity; we mock subprocess + isatty and verify
the channel-selection logic + that we pass the right args.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class PromptTestBase(unittest.TestCase):
    def setUp(self):
        for mod in list(sys.modules):
            if mod.startswith("lib"):
                del sys.modules[mod]
        from lib import prompt
        self.prompt = prompt
        self._saved_tmux = os.environ.pop("TMUX", None)

    def tearDown(self):
        if self._saved_tmux is not None:
            os.environ["TMUX"] = self._saved_tmux


class TestChannelSelection(PromptTestBase):
    def test_tmux_wins_when_in_tmux_and_tmux_installed(self):
        os.environ["TMUX"] = "/tmp/tmux-x/default,1,0"
        with patch("shutil.which", return_value="/usr/bin/tmux"):
            self.assertEqual(self.prompt._pick_channel(), "tmux")

    def test_zenity_wins_when_not_in_tmux(self):
        # No TMUX env, zenity available.
        which_results = {"tmux": None, "zenity": "/usr/bin/zenity"}
        with patch("shutil.which", side_effect=lambda x: which_results.get(x)):
            self.assertEqual(self.prompt._pick_channel(), "zenity")

    def test_tty_fallback_when_no_tmux_no_zenity(self):
        with patch("shutil.which", return_value=None), \
             patch("sys.stdin") as mock_stdin:
            mock_stdin.isatty.return_value = True
            self.assertEqual(self.prompt._pick_channel(), "tty")

    def test_none_when_headless_and_no_dialog_tools(self):
        with patch("shutil.which", return_value=None), \
             patch("sys.stdin") as mock_stdin:
            mock_stdin.isatty.return_value = False
            self.assertEqual(self.prompt._pick_channel(), "none")


class TestTmuxPopup(PromptTestBase):
    def test_tmux_channel_invokes_display_popup(self):
        """Verify the tmux channel: calls `tmux display-popup`, reads the
        value the helper script wrote, returns it.

        We simulate the popup by writing the value file ourselves — the
        helper's filesystem location is the second-to-last positional arg
        to the bash helper invocation in cmd."""
        os.environ["TMUX"] = "/tmp/x"

        captured_cmd = []
        def fake_run(cmd, *args, **kwargs):
            captured_cmd.append(cmd)
            # The bash helper writes to a path next to itself; we can find
            # it by introspecting tempfile.mkdtemp's most-recent directory.
            # Find the helper.sh path in cmd (last arg).
            for c in cmd:
                if str(c).endswith("helper.sh"):
                    out_path = Path(c).parent / "value"
                    out_path.write_text("user-pasted-secret\n")
                    break
            return MagicMock(returncode=0)

        with patch("subprocess.run", side_effect=fake_run):
            result = self.prompt._prompt_tmux("FOO", "test reason", timeout=5)
        self.assertEqual(result, "user-pasted-secret")
        # And we actually ran the right tmux command.
        self.assertTrue(any("display-popup" in c for c in captured_cmd[0]),
                        f"expected tmux display-popup, got {captured_cmd[0]}")

    def test_tmux_channel_returns_none_when_no_tmux_env(self):
        # No TMUX env set → bail.
        self.assertIsNone(self.prompt._prompt_tmux("FOO", "", timeout=5))

    def test_tmux_channel_returns_none_on_user_cancel(self):
        os.environ["TMUX"] = "/tmp/x"
        with patch("subprocess.run",
                   return_value=MagicMock(returncode=130)):  # Ctrl-C exit
            result = self.prompt._prompt_tmux("FOO", "", timeout=5)
        self.assertIsNone(result)

    def test_tmux_channel_returns_none_on_timeout(self):
        import subprocess
        os.environ["TMUX"] = "/tmp/x"
        with patch("subprocess.run",
                   side_effect=subprocess.TimeoutExpired(cmd="tmux", timeout=5)):
            result = self.prompt._prompt_tmux("FOO", "", timeout=5)
        self.assertIsNone(result)


class TestZenity(PromptTestBase):
    def test_zenity_calls_password_dialog(self):
        with patch("shutil.which", return_value="/usr/bin/zenity"), \
             patch("subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="zenity-pasted\n")):
            result = self.prompt._prompt_zenity("FOO", "reason", timeout=5)
        self.assertEqual(result, "zenity-pasted")

    def test_zenity_passes_reason_as_argv_text(self):
        """MED-3 (2026-05-31): reason text was previously sent on stdin,
        which `zenity --password` silently discards. It must be on `--text=`."""
        captured = []
        def fake_run(cmd, *args, **kwargs):
            captured.append(cmd)
            return MagicMock(returncode=0, stdout="value\n")
        with patch("shutil.which", return_value="/usr/bin/zenity"), \
             patch("subprocess.run", side_effect=fake_run):
            self.prompt._prompt_zenity("OPENAI_API_KEY",
                                       "needed to call gemini SDK", timeout=5)
        cmd = captured[0]
        text_args = [a for a in cmd if a.startswith("--text=")]
        self.assertEqual(len(text_args), 1, f"expected one --text= arg, got {cmd}")
        self.assertIn("gemini SDK", text_args[0],
                      "reason must reach the user via --text")
        self.assertIn("OPENAI_API_KEY", text_args[0])

    def test_zenity_returns_none_on_cancel(self):
        with patch("shutil.which", return_value="/usr/bin/zenity"), \
             patch("subprocess.run",
                   return_value=MagicMock(returncode=1, stdout="")):
            result = self.prompt._prompt_zenity("FOO", "", timeout=5)
        self.assertIsNone(result)

    def test_zenity_returns_none_when_not_installed(self):
        with patch("shutil.which", return_value=None):
            self.assertIsNone(self.prompt._prompt_zenity("FOO", "", timeout=5))


class TestPromptForSecretRouter(PromptTestBase):
    def test_explicit_channel_override(self):
        """Caller passing channel='tty' bypasses auto-detection."""
        with patch.object(self.prompt, "_prompt_tty",
                          return_value="explicit-channel") as mock_tty, \
             patch.object(self.prompt, "_prompt_tmux") as mock_tmux:
            os.environ["TMUX"] = "/tmp/x"  # would auto-pick tmux
            result = self.prompt.prompt_for_secret("FOO", channel="tty")
        self.assertEqual(result, "explicit-channel")
        mock_tty.assert_called_once()
        mock_tmux.assert_not_called()

    def test_none_channel_returns_none(self):
        """Headless + no dialog tools → no way to prompt → return None."""
        with patch.object(self.prompt, "_pick_channel", return_value="none"):
            self.assertIsNone(self.prompt.prompt_for_secret("FOO"))


if __name__ == "__main__":
    unittest.main()
