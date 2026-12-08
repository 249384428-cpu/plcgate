from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.audit import AuditLog  # noqa: E402


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / "audit.jsonl"
        self.audit = AuditLog(self.path)

    def test_empty_log_verifies(self) -> None:
        report = AuditLog.verify(self.path)
        self.assertTrue(report.ok)
        self.assertEqual(report.entries, 0)
        missing = AuditLog.verify(pathlib.Path(self.tmp.name) / "nope.jsonl")
        self.assertTrue(missing.ok)
        self.assertEqual(missing.entries, 0)

    def test_append_and_verify(self) -> None:
        for index in range(5):
            self.audit.append({"event": "write", "tag": f"t{index}", "value": index})
        report = AuditLog.verify(self.path)
        self.assertTrue(report.ok, report.message)
        self.assertEqual(report.entries, 5)
        entries = self.audit.entries()
        self.assertEqual([entry["seq"] for entry in entries], [1, 2, 3, 4, 5])
        self.assertEqual(entries[0]["prev_hash"], "0" * 64)
        self.assertEqual(entries[1]["prev_hash"], entries[0]["hash"])

    def test_hash_changes_with_content(self) -> None:
        first = self.audit.append({"event": "write", "value": 1})
        second = self.audit.append({"event": "write", "value": 2})
        self.assertNotEqual(first["hash"], second["hash"])

    def test_tamper_value(self) -> None:
        self.audit.append({"event": "write", "tag": "valve", "value": True})
        self.audit.append({"event": "write", "tag": "pump", "value": False})
        lines = self.path.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[0])
        record["value"] = False
        lines[0] = json.dumps(record, sort_keys=True, separators=(",", ":"))
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = AuditLog.verify(self.path)
        self.assertFalse(report.ok)
        self.assertEqual(report.broken_at, 1)

    def test_deleted_entry(self) -> None:
        for index in range(3):
            self.audit.append({"event": "write", "value": index})
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
        report = AuditLog.verify(self.path)
        self.assertFalse(report.ok)
        self.assertEqual(report.broken_at, 2)

    def test_reordered_entries(self) -> None:
        for index in range(3):
            self.audit.append({"event": "write", "value": index})
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.path.write_text("\n".join([lines[1], lines[0], lines[2]]) + "\n", encoding="utf-8")
        report = AuditLog.verify(self.path)
        self.assertFalse(report.ok)

    def test_resume_after_reopen(self) -> None:
        self.audit.append({"event": "write", "value": 1})
        reopened = AuditLog(self.path)
        reopened.append({"event": "write", "value": 2})
        entries = reopened.entries()
        self.assertEqual([entry["seq"] for entry in entries], [1, 2])
        self.assertTrue(AuditLog.verify(self.path).ok)

    def test_tail(self) -> None:
        for index in range(10):
            self.audit.append({"event": "write", "value": index})
        tail = self.audit.tail(3)
        self.assertEqual([entry["value"] for entry in tail], [7, 8, 9])
        self.assertEqual(len(self.audit), 10)

    def test_unicode_is_preserved(self) -> None:
        self.audit.append({"event": "write", "reason": "操作员确认开阀"})
        entry = self.audit.tail(1)[0]
        self.assertEqual(entry["reason"], "操作员确认开阀")
        self.assertTrue(AuditLog.verify(self.path).ok)


if __name__ == "__main__":
    unittest.main()
