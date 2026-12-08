"""Modbus RTU framing (unit id + PDU + CRC-16), including a resyncing decoder.

RTU has no length field, so the frame size has to be derived from the function
code. The derivation differs between requests and responses, which is why the
decoder is told which role it plays.
"""

from __future__ import annotations

from ..errors import ProtocolError
from .crc import append_crc, has_valid_crc
from .pdu import (
    FC_READ_COILS,
    FC_READ_DISCRETE_INPUTS,
    FC_READ_HOLDING_REGISTERS,
    FC_READ_INPUT_REGISTERS,
    FC_WRITE_MULTIPLE_COILS,
    FC_WRITE_MULTIPLE_REGISTERS,
    FC_WRITE_SINGLE_COIL,
    FC_WRITE_SINGLE_REGISTER,
)

CRC_SIZE = 2


def frame(unit: int, pdu: bytes) -> bytes:
    """Build a complete RTU frame (unit + PDU + CRC)."""
    return append_crc(bytes([unit & 0xFF]) + pdu)


def request_pdu_length(fc: int, frame_bytes: bytes) -> int | None:
    """Total PDU length of a request, or None when more bytes are needed."""
    if fc in (FC_READ_COILS, FC_READ_DISCRETE_INPUTS, FC_READ_HOLDING_REGISTERS, FC_READ_INPUT_REGISTERS):
        return 5
    if fc in (FC_WRITE_SINGLE_COIL, FC_WRITE_SINGLE_REGISTER):
        return 5
    if fc in (FC_WRITE_MULTIPLE_COILS, FC_WRITE_MULTIPLE_REGISTERS):
        if len(frame_bytes) < 7:  # unit + fc + addr(2) + qty(2) + byte count
            return None
        return 6 + frame_bytes[6]
    return -1


def response_pdu_length(fc: int, frame_bytes: bytes) -> int | None:
    """Total PDU length of a response, or None when more bytes are needed."""
    if fc & 0x80:
        return 2
    if fc in (FC_READ_COILS, FC_READ_DISCRETE_INPUTS, FC_READ_HOLDING_REGISTERS, FC_READ_INPUT_REGISTERS):
        if len(frame_bytes) < 3:  # unit + fc + byte count
            return None
        return 2 + frame_bytes[2]
    if fc in (FC_WRITE_SINGLE_COIL, FC_WRITE_SINGLE_REGISTER):
        return 5
    if fc in (FC_WRITE_MULTIPLE_COILS, FC_WRITE_MULTIPLE_REGISTERS):
        return 5
    return -1


class RtuDecoder:
    """Incremental RTU decoder that resynchronises after CRC or length errors.

    A frame whose CRC does not check out is discarded as a whole, which keeps
    the next frame intact when a byte inside this one was corrupted. A real
    serial line also uses the 3.5 character silent interval to find boundaries;
    on a TCP stream we only have the function code and the CRC to go on, so a
    frame that is additionally truncated may cost two frames. That is a fair
    trade for a test and simulation tool.
    """

    MAX_FRAME = 1 + 253 + CRC_SIZE

    def __init__(self, role: str = "response") -> None:
        if role not in ("request", "response"):
            raise ValueError("role must be 'request' or 'response'")
        self.role = role
        self._buffer = bytearray()
        self.crc_errors = 0
        self.dropped_bytes = 0

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buffer.extend(data)
        frames: list[tuple[int, bytes]] = []
        while len(self._buffer) >= 4:
            unit = self._buffer[0]
            fc = self._buffer[1]
            length = (
                request_pdu_length(fc, self._buffer)
                if self.role == "request"
                else response_pdu_length(fc, self._buffer)
            )
            if length is None:
                # Not enough bytes yet: wait for the rest of the frame instead
                # of mistaking a short read for a broken frame.
                break
            if length < 0 or length > 253:
                # Unknown function code or an impossible length: the stream has
                # lost framing. Drop one byte and look for the next header.
                self.dropped_bytes += 1
                del self._buffer[0]
                continue
            total = 1 + length + CRC_SIZE
            if len(self._buffer) < total:
                if len(self._buffer) > self.MAX_FRAME:
                    self.dropped_bytes += 1
                    del self._buffer[0]
                    continue
                break
            candidate = bytes(self._buffer[:total])
            if not has_valid_crc(candidate):
                self.crc_errors += 1
                self.dropped_bytes += total
                del self._buffer[:total]
                continue
            del self._buffer[:total]
            frames.append((unit, candidate[1:-CRC_SIZE]))
        return frames

    @property
    def pending(self) -> int:
        return len(self._buffer)


def split_frame(data: bytes, role: str = "request") -> tuple[int, bytes]:
    """Decode exactly one complete RTU frame."""
    if len(data) < 4:
        raise ProtocolError("RTU frame is shorter than 4 bytes")
    unit = data[0]
    fc = data[1]
    length = request_pdu_length(fc, data) if role == "request" else response_pdu_length(fc, data)
    if length is None:
        raise ProtocolError("RTU frame is incomplete")
    if length < 0:
        raise ProtocolError(f"cannot derive RTU frame length for FC 0x{fc:02X}")
    total = 1 + length + CRC_SIZE
    if len(data) != total:
        raise ProtocolError(f"RTU frame is {len(data)} bytes, expected {total}")
    if not has_valid_crc(data):
        raise ProtocolError("RTU CRC mismatch")
    return unit, data[1:-CRC_SIZE]
