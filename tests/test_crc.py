from __future__ import annotations

import pathlib
import random
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.modbus.crc import append_crc, crc16, crc16_bitwise, has_valid_crc  # noqa: E402


class CrcTests(unittest.TestCase):
    def test_check_value(self) -> None:
        # The canonical CRC-16/MODBUS check value.
        self.assertEqual(crc16(b"123456789"), 0x4B37)

    def test_published_frames(self) -> None:
        vectors = {
            "010300000001": "840a",
            "01030000000a": "c5cd",
            "1103006b0003": "7687",
            "010600010017": "9804",
            "010100000008": "3dcc",
        }
        for frame, crc in vectors.items():
            with self.subTest(frame=frame):
                self.assertEqual(append_crc(bytes.fromhex(frame)).hex(), frame + crc)

    def test_table_matches_bitwise(self) -> None:
        rng = random.Random(7)
        for _ in range(200):
            data = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 40)))
            self.assertEqual(crc16(data), crc16_bitwise(data))

    def test_wire_order_is_low_byte_first(self) -> None:
        frame = bytes.fromhex("010300000001")
        crc = crc16(frame)
        wire = append_crc(frame)
        self.assertEqual(wire[-2], crc & 0xFF)
        self.assertEqual(wire[-1], crc >> 8)

    def test_validation(self) -> None:
        good = append_crc(bytes.fromhex("010300000001"))
        self.assertTrue(has_valid_crc(good))
        self.assertFalse(has_valid_crc(b"\x01\x03"))
        bad = bytearray(good)
        bad[-1] ^= 0x01
        self.assertFalse(has_valid_crc(bytes(bad)))


if __name__ == "__main__":
    unittest.main()
