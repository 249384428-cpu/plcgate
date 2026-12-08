from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.client import ModbusClient  # noqa: E402
from plcgate.config import build_stores, parse_device  # noqa: E402
from plcgate.conformance import run_conformance  # noqa: E402
from plcgate.demo import DEMO_MAP  # noqa: E402
from plcgate.faults import FaultInjector, FaultRule  # noqa: E402
from plcgate.modbus.transport import TcpTransport  # noqa: E402
from plcgate.server import ModbusServer  # noqa: E402


class ConformanceTests(unittest.TestCase):
    def test_simulator_passes_every_check(self) -> None:
        device = parse_device(DEMO_MAP)
        stores = build_stores(device)
        server = ModbusServer(stores, host="127.0.0.1", port=0)
        port = server.start()
        try:
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=2.0), 1)
            report = run_conformance(client, unit=1, address_base=9000)
            client.close()
        finally:
            server.stop()
        self.assertTrue(report.ok, report.text())
        self.assertEqual(report.failed, 0, report.text())
        self.assertEqual(report.passed, 18, report.text())
        self.assertEqual(report.skipped, 0, report.text())

    def test_report_shape(self) -> None:
        device = parse_device(DEMO_MAP)
        stores = build_stores(device)
        server = ModbusServer(stores, host="127.0.0.1", port=0)
        port = server.start()
        try:
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=2.0), 1)
            report = run_conformance(client, unit=1, address_base=9000)
            client.close()
        finally:
            server.stop()
        payload = report.to_dict()
        self.assertEqual(payload["unit"], 1)
        self.assertEqual(payload["passed"], 18)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["checks"]), 18)
        for check in payload["checks"]:
            self.assertIn(check["status"], ("pass", "fail", "skip"))
        text = report.text()
        self.assertIn("18 passed", text)
        self.assertIn("PASS  read holding registers", text)

    def test_faulty_device_fails(self) -> None:
        device = parse_device(DEMO_MAP)
        stores = build_stores(device)
        faults = FaultInjector([FaultRule(action="exception", function=3, code=0x04)])
        server = ModbusServer(stores, host="127.0.0.1", port=0, faults=faults)
        port = server.start()
        try:
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=1.0), 1)
            report = run_conformance(client, unit=1, address_base=9000)
            client.close()
        finally:
            server.stop()
        self.assertFalse(report.ok)
        self.assertGreater(report.failed, 0)
        failed_ids = {check.id for check in report.results if check.status == "fail"}
        self.assertIn("read_holding", failed_ids)

    def test_unreachable_address_skips_write_checks(self) -> None:
        device = parse_device(DEMO_MAP)
        stores = build_stores(device)
        server = ModbusServer(stores, host="127.0.0.1", port=0)
        port = server.start()
        try:
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=2.0), 1)
            report = run_conformance(client, unit=1, address_base=40000)
            client.close()
        finally:
            server.stop()
        statuses = {check.id: check.status for check in report.results}
        self.assertEqual(statuses["write_register"], "skip")
        self.assertEqual(statuses["stability"], "skip")


if __name__ == "__main__":
    unittest.main()
