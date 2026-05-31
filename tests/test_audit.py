"""Tests for lib/audit.py — append-only log, no-raise contract."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class AuditTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schatz-audit-")
        os.environ["SCHATZTRUHE_ROOT"] = self.tmp
        for mod in list(sys.modules):
            if mod.startswith("lib"):
                del sys.modules[mod]
        from lib import audit, store
        self.audit = audit
        self.store = store

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("SCHATZTRUHE_ROOT", None)


class TestLog(AuditTestBase):
    def test_log_writes_entry(self):
        self.audit.log("add", name="FOO", reason="test")
        entries = self.audit.tail()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["event"], "add")
        self.assertEqual(entries[0]["name"], "FOO")
        self.assertEqual(entries[0]["reason"], "test")
        self.assertIn("ts", entries[0])

    def test_log_appends_not_overwrites(self):
        self.audit.log("add", name="FOO")
        self.audit.log("remove", name="FOO")
        self.audit.log("add", name="BAR")
        entries = self.audit.tail()
        self.assertEqual(len(entries), 3)
        self.assertEqual([e["event"] for e in entries], ["add", "remove", "add"])

    def test_log_never_raises_on_io_error(self):
        """Audit MUST swallow errors silently — failing to log can't break
        the operation being audited."""
        with patch("pathlib.Path.open", side_effect=OSError("disk full")):
            # Should not raise.
            self.audit.log("add", name="FOO")

    def test_log_handles_unicode_in_fields(self):
        self.audit.log("add", name="FOO", reason="🔑 emoji reason")
        entries = self.audit.tail()
        self.assertEqual(entries[0]["reason"], "🔑 emoji reason")

    def test_audit_file_chmod_600(self):
        import stat as st
        self.audit.log("add", name="FOO")
        mode = st.S_IMODE(os.stat(self.store.AUDIT_FILE).st_mode)
        self.assertEqual(mode, 0o600)


class TestTail(AuditTestBase):
    def test_tail_empty_when_no_file(self):
        self.assertEqual(self.audit.tail(), [])

    def test_tail_returns_last_n(self):
        for i in range(10):
            self.audit.log("test", index=i)
        last3 = self.audit.tail(n=3)
        self.assertEqual(len(last3), 3)
        self.assertEqual([e["index"] for e in last3], [7, 8, 9])

    def test_tail_skips_corrupt_lines(self):
        self.audit.log("add", name="FOO")
        with self.store.AUDIT_FILE.open("a") as f:
            f.write("not json\n")
        self.audit.log("add", name="BAR")
        entries = self.audit.tail()
        # The corrupt line is skipped; the two valid ones remain.
        self.assertEqual(len(entries), 2)


if __name__ == "__main__":
    unittest.main()
