from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate import cli  # noqa: E402
from plcgate.demo import DEMO_MAP  # noqa: E402
from plcgate.modbus.datastore import DataStore  # noqa: E402
from plcgate.server import ModbusServer  # noqa: E402


def run(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.map_path = self.dir / "map.json"
        self.map_path.write_text(json.dumps(DEMO_MAP), encoding="utf-8")

    def test_doctor(self) -> None:
        code, out, _ = run(["doctor"])
        self.assertEqual(code, 0)
        self.assertIn("6/6 checks passed", out)
        self.assertIn("crc16 check value", out)

    def test_tags(self) -> None:
        code, out, _ = run(["tags", "--config", str(self.map_path)])
        self.assertEqual(code, 0)
        self.assertIn("pump-station", out)
        self.assertIn("level_setpoint", out)
        self.assertIn("rw", out)

    def test_tags_json(self) -> None:
        code, out, _ = run(["tags", "--config", str(self.map_path), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertIn("pump-station", payload)

    def test_missing_config(self) -> None:
        code, _, err = run(["tags", "--config", str(self.dir / "nope.json")])
        self.assertEqual(code, 2)
        self.assertIn("not found", err)

    def test_lockout_commands(self) -> None:
        path = self.dir / "lockout.flag"
        code, out, _ = run(["lockout", "status", "--path", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("clear", out)
        code, out, _ = run(["lockout", "set", "--path", str(path), "--reason", "test drill"])
        self.assertEqual(code, 0)
        self.assertTrue(path.exists())
        code, out, _ = run(["lockout", "status", "--path", str(path)])
        self.assertIn("LOCKED", out)
        code, out, _ = run(["lockout", "clear", "--path", str(path)])
        self.assertFalse(path.exists())

    def test_audit_commands(self) -> None:
        from plcgate.audit import AuditLog

        path = self.dir / "audit.jsonl"
        log = AuditLog(path)
        log.append({"event": "write", "tag": "valve_open", "value": True})
        log.append({"event": "write", "tag": "pump_run", "value": True})
        code, out, _ = run(["audit", "verify", "--path", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("2 entries verified", out)
        code, out, _ = run(["audit", "tail", "--path", str(path), "-n", "1"])
        self.assertIn("pump_run", out)

    def test_audit_verify_detects_tampering(self) -> None:
        from plcgate.audit import AuditLog

        path = self.dir / "audit.jsonl"
        AuditLog(path).append({"event": "write", "value": 1})
        lines = path.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[0])
        record["value"] = 2
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        code, _, err = run(["audit", "verify", "--path", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("first bad entry", err)

    def test_write_requires_yes(self) -> None:
        code, _, err = run(
            ["write", "--target", "tcp://127.0.0.1:1", "--address", "0", "--value", "1"]
        )
        self.assertEqual(code, 2)
        self.assertIn("--yes", err)

    def test_serve_and_read_write(self) -> None:
        server = ModbusServer({1: DataStore()}, host="127.0.0.1", port=0)
        port = server.start()
        target = f"tcp://127.0.0.1:{port}"
        try:
            code, out, _ = run(
                ["write", "--target", target, "--area", "holding", "--address", "10",
                 "--value", "0x1234", "0x5678", "--yes"]
            )
            self.assertEqual(code, 0)
            self.assertIn("wrote 2", out)
            code, out, _ = run(
                ["read", "--target", target, "--area", "holding", "--address", "10", "--count", "2"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), "4660, 22136")
        finally:
            server.stop()

    def test_scan(self) -> None:
        server = ModbusServer({1: DataStore(), 3: DataStore()}, host="127.0.0.1", port=0)
        port = server.start()
        try:
            code, out, _ = run(
                ["scan", "--host", "127.0.0.1", "--port", str(port), "--start", "1", "--end", "5",
                 "--timeout", "0.3"]
            )
            self.assertEqual(code, 0)
            self.assertIn("unit   1", out)
            self.assertIn("unit   3", out)
        finally:
            server.stop()

    def test_conformance_cli(self) -> None:
        server = ModbusServer({1: DataStore()}, host="127.0.0.1", port=0)
        port = server.start()
        report_path = self.dir / "report.json"
        try:
            code, out, _ = run(
                ["conformance", "--host", "127.0.0.1", "--port", str(port), "--json", str(report_path)]
            )
        finally:
            server.stop()
        self.assertEqual(code, 0, out)
        self.assertIn("18 passed", out)
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(payload["ok"])

    def test_serve_duration(self) -> None:
        code, out, _ = run(
            ["serve", "--config", str(self.map_path), "--port", "0", "--duration", "0.2", "--stats", "--quiet"]
        )
        self.assertEqual(code, 0)
        self.assertIn('"requests"', out)

    def test_mcp_simulate_exits_on_eof(self) -> None:
        with mock.patch("sys.stdin", io.StringIO("")):
            code, out, err = run(["mcp", "--config", str(self.map_path), "--simulate"])
        self.assertEqual(code, 0)
        self.assertIn("mcp:", err)
        self.assertEqual(out, "")

    def test_demo(self) -> None:
        report = self.dir / "demo.json"
        code, out, _ = run(["demo", "--json", str(report)])
        self.assertEqual(code, 0, out)
        self.assertIn("18/18 conformance checks", out)
        payload = json.loads(report.read_text(encoding="utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["conformance"]["passed"], 18)
        self.assertGreaterEqual(payload["audit"]["verification"]["entries"], 6)


if __name__ == "__main__":
    unittest.main()
