from __future__ import annotations

import contextlib
import json
import pathlib
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.client import ModbusClient  # noqa: E402
from plcgate.errors import ConfigError, DeviceException, ProtocolError, TransportError  # noqa: E402
from plcgate.faults import FaultInjector, FaultRule  # noqa: E402
from plcgate.modbus.datastore import DataStore  # noqa: E402
from plcgate.modbus.transport import TcpTransport  # noqa: E402
from plcgate.server import ModbusServer  # noqa: E402


@contextlib.contextmanager
def running(faults: FaultInjector):
    store = DataStore()
    store.write_registers("holding", 3, [0x1234])
    server = ModbusServer({1: store}, host="127.0.0.1", port=0, faults=faults)
    port = server.start()
    try:
        yield server, port
    finally:
        server.stop()


def rule(**kwargs) -> FaultRule:
    return FaultRule(**kwargs)


class RuleTests(unittest.TestCase):
    def test_matching(self) -> None:
        injector = FaultInjector([rule(action="drop", unit=2, function=3)])
        self.assertTrue(injector.rules[0].matches(2, 3))
        self.assertFalse(injector.rules[0].matches(1, 3))
        self.assertFalse(injector.rules[0].matches(2, 4))

    def test_probability_zero_never_applies(self) -> None:
        injector = FaultInjector([rule(action="drop", probability=0.0)], seed=1)
        for _ in range(50):
            self.assertIsNotNone(injector.apply(1, 3, b"\x03\x02\x00\x01").pdu)

    def test_probability_one_always_applies(self) -> None:
        injector = FaultInjector([rule(action="drop", probability=1.0)])
        self.assertIsNone(injector.apply(1, 3, b"\x03\x02\x00\x01").pdu)

    def test_every_nth(self) -> None:
        injector = FaultInjector([rule(action="exception", every=2, code=4)])
        outcomes = [injector.apply(1, 3, b"\x03\x02\x00\x01").pdu for _ in range(4)]
        self.assertIsNotNone(outcomes[0])
        self.assertEqual(outcomes[1], b"\x83\x04")
        self.assertIsNotNone(outcomes[2])
        self.assertEqual(outcomes[3], b"\x83\x04")

    def test_limit(self) -> None:
        injector = FaultInjector([rule(action="exception", limit=2, code=6)])
        applied = [injector.apply(1, 3, b"\x03\x02\x00\x01").pdu for _ in range(5)]
        self.assertEqual(sum(1 for pdu in applied if pdu and pdu[0] & 0x80), 2)

    def test_invalid_rule(self) -> None:
        with self.assertRaises(ConfigError):
            FaultRule(action="explode")
        with self.assertRaises(ConfigError):
            FaultRule(action="drop", probability=1.5)

    def test_from_dict_and_file(self) -> None:
        document = {
            "seed": 3,
            "rules": [
                {"name": "flaky", "action": "drop", "function": 3, "probability": 0.5},
                {"action": "delay", "delay_ms": 10, "unit": 1},
            ],
        }
        injector = FaultInjector.from_dict(document)
        self.assertEqual(injector.seed, 3)
        self.assertEqual(injector.rules[0].name, "flaky")
        self.assertEqual(injector.rules[1].delay_ms, 10)
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "faults.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual(len(FaultInjector.from_json(path).rules), 2)
        self.assertEqual(injector.stats()[0]["name"], "flaky")


class InjectedServerTests(unittest.TestCase):
    def test_drop_causes_timeout(self) -> None:
        with running(FaultInjector([rule(action="drop", probability=1.0)])) as (server, port):
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=0.25), 1)
            with self.assertRaises(TransportError):
                client.read_holding_registers(3, 1)
            self.assertEqual(server.stats.snapshot()["faults"], 1)
            client.close()

    def test_exception_injection(self) -> None:
        with running(FaultInjector([rule(action="exception", code=0x04)])) as (_, port):
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=1.0), 1)
            with self.assertRaises(DeviceException) as ctx:
                client.read_holding_registers(3, 1)
            self.assertEqual(ctx.exception.code, 0x04)
            client.close()

    def test_corruption_is_detected(self) -> None:
        for seed in range(5):
            with self.subTest(seed=seed), running(
                FaultInjector([rule(action="corrupt")], seed=seed)
            ) as (_, port):
                client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=1.0), 1)
                try:
                    values = client.read_holding_registers(3, 1)
                except (ProtocolError, DeviceException, TransportError):
                    pass
                else:
                    self.assertNotEqual(values[0], 0x1234, "corruption was not detected at all")
                client.close()

    def test_duplicate_response(self) -> None:
        with running(FaultInjector([rule(action="duplicate")])) as (_, port):
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=1.0), 1)
            self.assertEqual(client.read_holding_registers(3, 1), [0x1234])
            self.assertEqual(client.read_holding_registers(3, 1), [0x1234])
            client.close()

    def test_delay(self) -> None:
        with running(FaultInjector([rule(action="delay", delay_ms=80)])) as (_, port):
            client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=2.0), 1)
            started = time.perf_counter()
            client.read_holding_registers(3, 1)
            elapsed = time.perf_counter() - started
            self.assertGreaterEqual(elapsed, 0.07)
            client.close()


if __name__ == "__main__":
    unittest.main()
