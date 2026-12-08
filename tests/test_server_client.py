from __future__ import annotations

import pathlib
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.client import ModbusClient  # noqa: E402
from plcgate.config import build_stores, parse_device  # noqa: E402
from plcgate.device import TagDevice  # noqa: E402
from plcgate.errors import DeviceException, TransportError  # noqa: E402
from plcgate.modbus import mbap, pdu, rtu  # noqa: E402
from plcgate.modbus.transport import RtuTcpTransport, TcpTransport  # noqa: E402
from plcgate.server import ModbusServer  # noqa: E402

DOCUMENT = {
    "id": "rig",
    "name": "Rig",
    "units": [
        {
            "id": 1,
            "name": "Rig PLC",
            "tags": [
                {"name": "run", "area": "coil", "address": 0},
                {"name": "level", "area": "holding", "address": 100, "scale": 0.01, "unit": "m"},
                {"name": "pressure", "area": "input", "address": 5, "type": "float32"},
                {"name": "volume", "area": "input", "address": 7, "type": "uint32"},
            ],
        }
    ],
}


class ServerFixture(unittest.TestCase):
    framing = "mbap"

    @classmethod
    def setUpClass(cls) -> None:
        cls.device = parse_device(DOCUMENT)
        cls.stores = build_stores(cls.device)
        cls.server = ModbusServer(cls.stores, host="127.0.0.1", port=0, framing=cls.framing)
        cls.port = cls.server.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def client(self, unit: int = 1, timeout: float = 2.0) -> ModbusClient:
        transport = (
            TcpTransport("127.0.0.1", self.port, timeout)
            if self.framing == "mbap"
            else RtuTcpTransport("127.0.0.1", self.port, timeout)
        )
        return ModbusClient(transport, unit)

    def raw_socket(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
        sock.settimeout(2.0)
        return sock


class TcpTests(ServerFixture):
    def test_read_write_all_functions(self) -> None:
        client = self.client()
        client.write_registers(100, [420, 7])
        self.assertEqual(client.read_holding_registers(100, 2), [420, 7])
        client.write_registers(200, [1, 2, 3])
        self.assertEqual(client.read_holding_registers(200, 3), [1, 2, 3])
        client.write_coils(0, [True, False, True])
        self.assertEqual(client.read_coils(0, 3), [True, False, True])
        client.write_coil(5, True)
        self.assertTrue(client.read_coils(5, 1)[0])
        client.write_register(300, 0xBEEF)
        self.assertEqual(client.read_holding_registers(300, 1), [0xBEEF])
        client.close()

    def test_read_input_registers(self) -> None:
        client = self.client()
        client.write_registers(400, [11, 22])
        # input registers are a separate area and stay 0 unless seeded
        self.assertEqual(client.read_input_registers(400, 2), [0, 0])
        client.close()

    def test_exception_codes(self) -> None:
        client = self.client()
        with self.assertRaises(DeviceException) as ctx:
            client.read_holding_registers(60000, 10)
        self.assertEqual(ctx.exception.code, 0x02)
        with self.assertRaises(DeviceException) as ctx:
            client.read_holding_registers(0, 126)
        self.assertEqual(ctx.exception.code, 0x03)
        client.close()

    def test_unknown_unit(self) -> None:
        client = self.client(unit=99)
        with self.assertRaises(DeviceException) as ctx:
            client.read_holding_registers(0, 1)
        self.assertEqual(ctx.exception.code, 0x0B)
        client.close()

    def test_fragmented_request(self) -> None:
        sock = self.raw_socket()
        frame = mbap.pack(0x4242, 1, pdu.build_request(pdu.ReadRequest(3, 100, 1)))
        for chunk in (frame[:1], frame[1:4], frame[4:]):
            sock.sendall(chunk)
            time.sleep(0.01)
        response = _recv_frame(sock)
        self.assertEqual(response[0], 0x4242)
        self.assertEqual(response[2][0], 0x03)
        sock.close()

    def test_pipelined_requests(self) -> None:
        sock = self.raw_socket()
        first = mbap.pack(0x0001, 1, pdu.build_request(pdu.ReadRequest(3, 100, 1)))
        second = mbap.pack(0x0002, 1, pdu.build_request(pdu.ReadRequest(3, 101, 1)))
        # One decoder for both frames: both responses may arrive in one recv.
        decoder = mbap.FrameDecoder()
        sock.sendall(first + second)
        responses = _recv_frames(sock, 2, decoder)
        self.assertEqual([response[0] for response in responses], [0x0001, 0x0002])
        sock.close()

    def test_concurrent_clients(self) -> None:
        errors: list[Exception] = []

        def worker() -> None:
            try:
                client = self.client()
                for _ in range(20):
                    client.read_holding_registers(100, 4)
                client.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

    def test_stats(self) -> None:
        client = self.client()
        client.read_holding_registers(100, 1)
        client.close()
        snapshot = self.server.stats.snapshot()
        self.assertGreaterEqual(snapshot["requests"], 1)
        self.assertIn("READ_HOLDING_REGISTERS", snapshot["per_function"])
        self.assertEqual(snapshot["per_unit"].get(1, 0) >= 1, True)

    def test_tag_device_over_tcp(self) -> None:
        device = TagDevice.remote(parse_device(DOCUMENT), TcpTransport("127.0.0.1", self.port))
        result = device.write_tag("level", 3.5)
        self.assertTrue(result.verified)
        self.assertEqual(device.read_tag("level").value, 3.5)
        device.close()

    def test_timeout_on_silent_server(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        client = ModbusClient(TcpTransport("127.0.0.1", port, timeout=0.2), 1)
        try:
            with self.assertRaises(TransportError):
                client.read_holding_registers(0, 1)
        finally:
            client.close()
            listener.close()


class RtuOverTcpTests(ServerFixture):
    framing = "rtu"

    def test_roundtrip_rTU(self) -> None:
        client = self.client()
        client.write_registers(100, [1, 2, 3])
        self.assertEqual(client.read_holding_registers(100, 3), [1, 2, 3])
        client.close()

    def test_rtu_frame_shape(self) -> None:
        sock = self.raw_socket()
        sock.sendall(rtu.frame(1, pdu.build_request(pdu.ReadRequest(3, 100, 1))))
        unit, response = _recv_rtu(sock)
        self.assertEqual(unit, 1)
        self.assertEqual(response[0], 0x03)
        self.assertEqual(response[1], 2)
        sock.close()


def _recv_frames(
    sock: socket.socket, count: int, decoder: mbap.FrameDecoder | None = None
) -> list[tuple[int, int, bytes]]:
    decoder = decoder or mbap.FrameDecoder()
    frames: list[tuple[int, int, bytes]] = []
    deadline = time.monotonic() + 2.0
    while len(frames) < count and time.monotonic() < deadline:
        chunk = sock.recv(1024)
        if not chunk:
            raise AssertionError("server closed the connection")
        frames.extend(decoder.feed(chunk))
    if len(frames) < count:
        raise AssertionError(f"expected {count} responses, got {len(frames)}")
    return frames


def _recv_frame(sock: socket.socket) -> tuple[int, int, bytes]:
    return _recv_frames(sock, 1)[0]


def _recv_rtu(sock: socket.socket) -> tuple[int, bytes]:
    decoder = rtu.RtuDecoder(role="response")
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        chunk = sock.recv(1024)
        if not chunk:
            raise AssertionError("server closed the connection")
        frames = decoder.feed(chunk)
        if frames:
            return frames[0]
    raise AssertionError("no response")


if __name__ == "__main__":
    unittest.main()
