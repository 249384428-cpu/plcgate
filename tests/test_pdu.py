from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.errors import ILLEGAL_DATA_VALUE, ILLEGAL_FUNCTION, ProtocolError  # noqa: E402
from plcgate.modbus import pdu  # noqa: E402


class RequestParsingTests(unittest.TestCase):
    def test_read_request(self) -> None:
        request = pdu.parse_request(bytes.fromhex("0300000002"))
        self.assertEqual((request.fc, request.address, request.count), (3, 0, 2))

    def test_read_limits(self) -> None:
        for fc, limit in ((1, 2000), (2, 2000), (3, 125), (4, 125)):
            pdu.parse_request(bytes([fc]) + (0).to_bytes(2, "big") + limit.to_bytes(2, "big"))
            with self.assertRaises(ProtocolError) as ctx:
                pdu.parse_request(
                    bytes([fc]) + (0).to_bytes(2, "big") + (limit + 1).to_bytes(2, "big")
                )
            self.assertEqual(ctx.exception.code, ILLEGAL_DATA_VALUE)
            with self.assertRaises(ProtocolError):
                pdu.parse_request(bytes([fc]) + (0).to_bytes(2, "big") + b"\x00\x00")

    def test_write_single_coil_validation(self) -> None:
        good = bytes.fromhex("050000FF00")
        self.assertTrue(pdu.parse_request(good).coil_value)
        with self.assertRaises(ProtocolError) as ctx:
            pdu.parse_request(bytes.fromhex("0500001234"))
        self.assertEqual(ctx.exception.code, ILLEGAL_DATA_VALUE)

    def test_write_multiple_coils_byte_count(self) -> None:
        # 10 coils need 2 bytes; the frame claims 1.
        with self.assertRaises(ProtocolError) as ctx:
            pdu.parse_request(bytes.fromhex("0F0000000A01FF"))
        self.assertEqual(ctx.exception.code, ILLEGAL_DATA_VALUE)
        request = pdu.parse_request(bytes.fromhex("0F0000000A02FF03"))
        self.assertEqual(request.count, 10)
        self.assertEqual(request.values[:3], (1, 1, 1))

    def test_write_multiple_registers_byte_count(self) -> None:
        with self.assertRaises(ProtocolError):
            pdu.parse_request(bytes.fromhex("10000000010400010002"))
        request = pdu.parse_request(bytes.fromhex("10000000020400010002"))
        self.assertEqual(request.values, (1, 2))

    def test_unsupported_function(self) -> None:
        with self.assertRaises(ProtocolError) as ctx:
            pdu.parse_request(bytes.fromhex("2B0E0100"))
        self.assertEqual(ctx.exception.code, ILLEGAL_FUNCTION)
        with self.assertRaises(ProtocolError):
            pdu.parse_request(b"")

    def test_truncated(self) -> None:
        for frame in (b"\x03", b"\x03\x00", b"\x03\x00\x00", b"\x0F\x00\x00\x00"):
            with self.subTest(frame=frame), self.assertRaises(ProtocolError):
                pdu.parse_request(frame)


class BuildAndResponseTests(unittest.TestCase):
    def test_build_request(self) -> None:
        self.assertEqual(
            pdu.build_request(pdu.ReadRequest(3, 0x10, 4)).hex(), "0300100004"
        )
        self.assertEqual(
            pdu.build_request(pdu.WriteSingleRequest(6, 0x10, 0x1234)).hex(), "0600101234"
        )
        self.assertEqual(
            pdu.build_request(pdu.WriteMultipleRequest(15, 0, (1, 0, 1))).hex(), "0f000000030105"
        )

    def test_build_read_response(self) -> None:
        self.assertEqual(pdu.build_read_response(3, [0x1234, 0x5678]).hex(), "030412345678")
        self.assertEqual(pdu.build_read_response(1, [1, 0, 1, 0, 1, 0, 1, 1]).hex(), "0101d5")

    def test_parse_response(self) -> None:
        response = pdu.parse_response(bytes.fromhex("030412345678"), 3, 2)
        self.assertEqual(response.values, (0x1234, 0x5678))
        bits = pdu.parse_response(bytes.fromhex("0101d5"), 1, 8)
        self.assertEqual(bits.values[:8], (1, 0, 1, 0, 1, 0, 1, 1))

    def test_response_validation(self) -> None:
        with self.assertRaises(ProtocolError):
            pdu.parse_response(bytes.fromhex("0402abcd"), 3, 1)
        with self.assertRaises(ProtocolError):
            pdu.parse_response(bytes.fromhex("0306aabb"), 3, 3)
        with self.assertRaises(ProtocolError) as ctx:
            pdu.parse_response(bytes.fromhex("8302"), 3, 1)
        self.assertEqual(ctx.exception.code, 0x02)

    def test_exception_helpers(self) -> None:
        frame = pdu.build_exception(3, 2)
        self.assertEqual(frame.hex(), "8302")
        self.assertTrue(pdu.is_exception_response(frame))
        self.assertFalse(pdu.is_exception_response(bytes.fromhex("03020001")))


if __name__ == "__main__":
    unittest.main()
