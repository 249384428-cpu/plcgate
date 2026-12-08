"""Modbus TCP framing: the 7 byte MBAP header (Modbus Messaging on TCP/IP V1.0b)."""

from __future__ import annotations

import struct

MBAP_PREFIX_SIZE = 6  # transaction, protocol, length
MBAP_SIZE = 7  # ... plus unit id
PROTOCOL_ID = 0
MAX_PDU_SIZE = 253


def pack(tid: int, unit: int, pdu: bytes) -> bytes:
    """Build a complete Modbus TCP frame."""
    if len(pdu) > MAX_PDU_SIZE:
        raise ValueError(f"PDU is {len(pdu)} bytes, maximum is {MAX_PDU_SIZE}")
    return struct.pack(">HHHB", tid & 0xFFFF, PROTOCOL_ID, len(pdu) + 1, unit & 0xFF) + pdu


def unpack_prefix(prefix: bytes) -> tuple[int, int, int]:
    """Decode the 6 byte prefix -> (transaction_id, protocol_id, length)."""
    if len(prefix) != MBAP_PREFIX_SIZE:
        raise ValueError(f"MBAP prefix must be {MBAP_PREFIX_SIZE} bytes")
    return struct.unpack(">HHH", prefix)


class FrameDecoder:
    """Incremental MBAP decoder.

    TCP is a stream: a single ``recv`` may return half a frame, two frames, or
    a frame plus the first byte of the next one. The decoder keeps the leftover
    bytes so callers never have to care.
    """

    def __init__(self, max_pdu_size: int = MAX_PDU_SIZE) -> None:
        self._buffer = bytearray()
        self._max_pdu_size = max_pdu_size
        self.frames_decoded = 0
        self.protocol_errors = 0

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        self._buffer.extend(data)
        frames: list[tuple[int, int, bytes]] = []
        while len(self._buffer) >= MBAP_PREFIX_SIZE:
            tid, protocol_id, length = unpack_prefix(bytes(self._buffer[:MBAP_PREFIX_SIZE]))
            if protocol_id != PROTOCOL_ID or length < 2 or length > self._max_pdu_size + 1:
                # Unrecoverable: the stream has lost framing. Drop one byte and
                # let the caller decide to close the connection.
                self.protocol_errors += 1
                del self._buffer[0]
                continue
            total = MBAP_PREFIX_SIZE + length
            if len(self._buffer) < total:
                break
            unit = self._buffer[MBAP_PREFIX_SIZE]
            pdu = bytes(self._buffer[MBAP_SIZE:total])
            del self._buffer[:total]
            self.frames_decoded += 1
            frames.append((tid, unit, pdu))
        return frames

    @property
    def pending(self) -> int:
        return len(self._buffer)
