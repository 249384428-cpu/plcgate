"""Modbus RTU CRC-16 (polynomial 0xA001, reflected, init 0xFFFF)."""

from __future__ import annotations

_POLY = 0xA001


def _build_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ _POLY if crc & 1 else crc >> 1
        table.append(crc)
    return tuple(table)


_TABLE = _build_table()


def crc16(data: bytes) -> int:
    """Return the CRC-16/MODBUS of ``data`` as an integer."""
    crc = 0xFFFF
    for byte in data:
        crc = (crc >> 8) ^ _TABLE[(crc ^ byte) & 0xFF]
    return crc


def crc16_bitwise(data: bytes) -> int:
    """Bit-at-a-time reference implementation, used by the test suite."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ _POLY if crc & 1 else crc >> 1
    return crc


def append_crc(frame: bytes) -> bytes:
    """Append the CRC in wire order (low byte first)."""
    crc = crc16(frame)
    return frame + bytes((crc & 0xFF, crc >> 8))


def has_valid_crc(frame: bytes) -> bool:
    if len(frame) < 3:
        return False
    return crc16(frame[:-2]) == (frame[-2] | (frame[-1] << 8))
