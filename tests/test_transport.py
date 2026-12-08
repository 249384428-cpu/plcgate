from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.errors import TransportError  # noqa: E402
from plcgate.modbus.transport import (  # noqa: E402
    MemoryTransport,
    RtuTcpTransport,
    SocketTransport,
    TcpTransport,
    transport_from_url,
)


class UrlTests(unittest.TestCase):
    def test_tcp(self) -> None:
        transport = transport_from_url("tcp://192.168.0.10:502", timeout=1.5)
        self.assertIsInstance(transport, TcpTransport)
        self.assertEqual((transport.host, transport.port, transport.timeout), ("192.168.0.10", 502, 1.5))

    def test_tcp_defaults(self) -> None:
        transport = transport_from_url("tcp://plc.local")
        self.assertEqual((transport.host, transport.port), ("plc.local", 502))
        self.assertEqual(transport_from_url("tcp://").host, "127.0.0.1")

    def test_rtu_over_tcp(self) -> None:
        transport = transport_from_url("rtu://10.0.0.5:4000")
        self.assertIsInstance(transport, RtuTcpTransport)
        self.assertEqual(transport.framing, "rtu")

    def test_missing_scheme(self) -> None:
        with self.assertRaises(TransportError):
            transport_from_url("192.168.0.10:502")

    def test_unknown_scheme(self) -> None:
        with self.assertRaises(TransportError):
            transport_from_url("ftp://host:21")

    def test_bad_port(self) -> None:
        with self.assertRaises(TransportError):
            transport_from_url("tcp://host:not-a-port")

    def test_serial_needs_pyserial(self) -> None:
        try:
            import serial  # noqa: F401
        except ImportError:
            with self.assertRaises(TransportError) as ctx:
                transport_from_url("serial://COM3?baud=19200")
            self.assertIn("pyserial", str(ctx.exception))
        else:
            self.skipTest("pyserial is installed in this environment")

    def test_ipv6(self) -> None:
        transport = transport_from_url("tcp://[::1]:1502")
        self.assertEqual((transport.host, transport.port), ("::1", 1502))


class TransportBehaviourTests(unittest.TestCase):
    def test_memory_transport(self) -> None:
        seen = []

        def handler(unit, pdu):
            seen.append((unit, pdu))
            return b"\x03\x02\x00\x01"

        transport = MemoryTransport(handler, latency=0.01)
        self.assertEqual(transport.request(1, b"\x03\x00\x00\x00\x01"), b"\x03\x02\x00\x01")
        self.assertEqual(seen, [(1, b"\x03\x00\x00\x00\x01")])
        self.assertEqual(transport.requests, 1)
        transport.close()
        with self.assertRaises(TransportError):
            transport.request(1, b"")

    def test_connect_failure(self) -> None:
        transport = SocketTransport("127.0.0.1", 1, timeout=0.2)
        with self.assertRaises(TransportError):
            transport.connect()
        transport.close()

    def test_context_manager(self) -> None:
        transport = SocketTransport("127.0.0.1", 1, timeout=0.2)
        with self.assertRaises(TransportError), transport:
            pass
        transport.close()


if __name__ == "__main__":
    unittest.main()
