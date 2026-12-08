from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.errors import ProtocolError  # noqa: E402
from plcgate.modbus import mbap, rtu  # noqa: E402


class MbapTests(unittest.TestCase):
    def test_pack(self) -> None:
        frame = mbap.pack(0x1234, 7, bytes.fromhex("0300000001"))
        self.assertEqual(frame.hex(), "123400000006070300000001")
        tid, protocol, length = mbap.unpack_prefix(frame[:6])
        self.assertEqual((tid, protocol, length), (0x1234, 0, 6))

    def test_too_large_pdu(self) -> None:
        with self.assertRaises(ValueError):
            mbap.pack(1, 1, bytes(254))

    def test_decoder_one_byte_at_a_time(self) -> None:
        frame = mbap.pack(9, 1, bytes.fromhex("03020005"))
        decoder = mbap.FrameDecoder()
        frames = []
        for byte in frame:
            frames.extend(decoder.feed(bytes([byte])))
        self.assertEqual(frames, [(9, 1, bytes.fromhex("03020005"))])
        self.assertEqual(decoder.pending, 0)

    def test_decoder_two_frames_one_chunk(self) -> None:
        payload = mbap.pack(1, 1, bytes.fromhex("0302aabb")) + mbap.pack(
            2, 2, bytes.fromhex("0302ccdd")
        )
        frames = mbap.FrameDecoder().feed(payload)
        self.assertEqual(
            frames, [(1, 1, bytes.fromhex("0302aabb")), (2, 2, bytes.fromhex("0302ccdd"))]
        )

    def test_decoder_rejects_bad_protocol(self) -> None:
        decoder = mbap.FrameDecoder()
        decoder.feed(bytes.fromhex("0001 0009 0001 03")[:6])
        self.assertEqual(decoder.frames_decoded, 0)
        self.assertGreater(decoder.protocol_errors, 0)


class RtuTests(unittest.TestCase):
    def test_frame_roundtrip(self) -> None:
        frame = rtu.frame(1, bytes.fromhex("0300000001"))
        self.assertEqual(frame.hex(), "010300000001840a")
        unit, request = rtu.split_frame(frame, role="request")
        self.assertEqual(unit, 1)
        self.assertEqual(request.hex(), "0300000001")

    def test_bad_crc(self) -> None:
        frame = bytearray(rtu.frame(1, bytes.fromhex("0300000001")))
        frame[-1] ^= 0xFF
        with self.assertRaises(ProtocolError):
            rtu.split_frame(bytes(frame), role="request")

    def test_decoder_request_role(self) -> None:
        payload = rtu.frame(1, bytes.fromhex("0300000002")) + rtu.frame(
            2, bytes.fromhex("1000000001021234")
        )
        decoder = rtu.RtuDecoder(role="request")
        frames = []
        for byte in payload:
            frames.extend(decoder.feed(bytes([byte])))
        self.assertEqual([unit for unit, _ in frames], [1, 2])
        self.assertEqual(frames[1][1].hex(), "1000000001021234")

    def test_decoder_response_role(self) -> None:
        payload = rtu.frame(1, bytes.fromhex("0304aabbccdd"))
        decoder = rtu.RtuDecoder(role="response")
        frames = decoder.feed(payload)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][1].hex(), "0304aabbccdd")

    def test_decoder_resyncs_after_crc_error(self) -> None:
        good = rtu.frame(1, bytes.fromhex("0302aabb"))
        bad = bytearray(good)
        bad[-1] ^= 0xFF
        decoder = rtu.RtuDecoder(role="response")
        frames = decoder.feed(bytes(bad) + good)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][1].hex(), "0302aabb")
        self.assertEqual(decoder.crc_errors, 1)

    def test_unknown_function_is_dropped(self) -> None:
        decoder = rtu.RtuDecoder(role="request")
        frames = decoder.feed(bytes.fromhex("012b0e0100"))
        self.assertEqual(frames, [])
        self.assertGreater(decoder.dropped_bytes, 0)


if __name__ == "__main__":
    unittest.main()
