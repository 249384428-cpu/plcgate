"""Encoding and decoding of Modbus PDUs.

Only the function codes that plcgate can honestly support are implemented:
1, 2, 3, 4, 5, 6, 15 and 16. Everything else is answered with
ILLEGAL_FUNCTION, which is exactly what the specification asks a server to do.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from ..errors import ILLEGAL_DATA_VALUE, ILLEGAL_FUNCTION, ProtocolError

FC_READ_COILS = 0x01
FC_READ_DISCRETE_INPUTS = 0x02
FC_READ_HOLDING_REGISTERS = 0x03
FC_READ_INPUT_REGISTERS = 0x04
FC_WRITE_SINGLE_COIL = 0x05
FC_WRITE_SINGLE_REGISTER = 0x06
FC_WRITE_MULTIPLE_COILS = 0x0F
FC_WRITE_MULTIPLE_REGISTERS = 0x10

FUNCTION_NAMES = {
    FC_READ_COILS: "READ_COILS",
    FC_READ_DISCRETE_INPUTS: "READ_DISCRETE_INPUTS",
    FC_READ_HOLDING_REGISTERS: "READ_HOLDING_REGISTERS",
    FC_READ_INPUT_REGISTERS: "READ_INPUT_REGISTERS",
    FC_WRITE_SINGLE_COIL: "WRITE_SINGLE_COIL",
    FC_WRITE_SINGLE_REGISTER: "WRITE_SINGLE_REGISTER",
    FC_WRITE_MULTIPLE_COILS: "WRITE_MULTIPLE_COILS",
    FC_WRITE_MULTIPLE_REGISTERS: "WRITE_MULTIPLE_REGISTERS",
}

READ_BIT_FUNCTIONS = (FC_READ_COILS, FC_READ_DISCRETE_INPUTS)
READ_REGISTER_FUNCTIONS = (FC_READ_HOLDING_REGISTERS, FC_READ_INPUT_REGISTERS)
READ_FUNCTIONS = READ_BIT_FUNCTIONS + READ_REGISTER_FUNCTIONS
WRITE_FUNCTIONS = (
    FC_WRITE_SINGLE_COIL,
    FC_WRITE_SINGLE_REGISTER,
    FC_WRITE_MULTIPLE_COILS,
    FC_WRITE_MULTIPLE_REGISTERS,
)

MAX_READ_BITS = 2000
MAX_READ_REGISTERS = 125
MAX_WRITE_BITS = 1968
MAX_WRITE_REGISTERS = 123

COIL_ON = 0xFF00
COIL_OFF = 0x0000


def function_name(fc: int) -> str:
    return FUNCTION_NAMES.get(fc, f"FC_{fc:02X}")


@dataclass(frozen=True)
class ReadRequest:
    fc: int
    address: int
    count: int


@dataclass(frozen=True)
class WriteSingleRequest:
    fc: int
    address: int
    value: int

    @property
    def coil_value(self) -> bool:
        return self.value == COIL_ON


@dataclass(frozen=True)
class WriteMultipleRequest:
    fc: int
    address: int
    values: tuple[int, ...]

    @property
    def count(self) -> int:
        return len(self.values)


Request = ReadRequest | WriteSingleRequest | WriteMultipleRequest


@dataclass(frozen=True)
class ReadResponse:
    fc: int
    values: tuple[int, ...]


@dataclass(frozen=True)
class WriteResponse:
    fc: int
    address: int
    value: int | None = None
    count: int | None = None


Response = ReadResponse | WriteResponse


def _require_len(body: bytes, expected: int, fc: int) -> None:
    if len(body) != expected:
        raise ProtocolError(
            f"{function_name(fc)} expects {expected} data bytes, got {len(body)}",
            ILLEGAL_DATA_VALUE,
        )


def parse_request(pdu: bytes) -> Request:
    """Decode a request PDU. Raises :class:`ProtocolError` with a spec code."""
    if not pdu:
        raise ProtocolError("empty PDU", ILLEGAL_FUNCTION)
    fc, body = pdu[0], pdu[1:]

    if fc in READ_FUNCTIONS:
        _require_len(body, 4, fc)
        address, count = struct.unpack(">HH", body)
        limit = MAX_READ_BITS if fc in READ_BIT_FUNCTIONS else MAX_READ_REGISTERS
        if count < 1 or count > limit:
            raise ProtocolError(
                f"{function_name(fc)} quantity {count} outside 1..{limit}",
                ILLEGAL_DATA_VALUE,
            )
        return ReadRequest(fc, address, count)

    if fc in (FC_WRITE_SINGLE_COIL, FC_WRITE_SINGLE_REGISTER):
        _require_len(body, 4, fc)
        address, value = struct.unpack(">HH", body)
        if fc == FC_WRITE_SINGLE_COIL and value not in (COIL_ON, COIL_OFF):
            raise ProtocolError(
                f"FC05 value 0x{value:04X} is neither 0xFF00 nor 0x0000",
                ILLEGAL_DATA_VALUE,
            )
        return WriteSingleRequest(fc, address, value)

    if fc == FC_WRITE_MULTIPLE_COILS:
        if len(body) < 5:
            raise ProtocolError("FC15 request is truncated", ILLEGAL_DATA_VALUE)
        address, quantity, byte_count = struct.unpack(">HHB", body[:5])
        payload = body[5:]
        if quantity < 1 or quantity > MAX_WRITE_BITS:
            raise ProtocolError(
                f"FC15 quantity {quantity} outside 1..{MAX_WRITE_BITS}", ILLEGAL_DATA_VALUE
            )
        expected = (quantity + 7) // 8
        if byte_count != expected:
            raise ProtocolError(
                f"FC15 byte count {byte_count} does not match quantity {quantity}", ILLEGAL_DATA_VALUE
            )
        if len(payload) != byte_count:
            raise ProtocolError(
                f"FC15 payload is {len(payload)} bytes, byte count says {byte_count}",
                ILLEGAL_DATA_VALUE,
            )
        bits = tuple((payload[i // 8] >> (i % 8)) & 1 for i in range(quantity))
        return WriteMultipleRequest(fc, address, bits)

    if fc == FC_WRITE_MULTIPLE_REGISTERS:
        if len(body) < 5:
            raise ProtocolError("FC16 request is truncated", ILLEGAL_DATA_VALUE)
        address, quantity, byte_count = struct.unpack(">HHB", body[:5])
        payload = body[5:]
        if quantity < 1 or quantity > MAX_WRITE_REGISTERS:
            raise ProtocolError(
                f"FC16 quantity {quantity} outside 1..{MAX_WRITE_REGISTERS}", ILLEGAL_DATA_VALUE
            )
        if byte_count != quantity * 2:
            raise ProtocolError(
                f"FC16 byte count {byte_count} does not match quantity {quantity}", ILLEGAL_DATA_VALUE
            )
        if len(payload) != byte_count:
            raise ProtocolError(
                f"FC16 payload is {len(payload)} bytes, byte count says {byte_count}",
                ILLEGAL_DATA_VALUE,
            )
        values = struct.unpack(f">{quantity}H", payload)
        return WriteMultipleRequest(fc, address, tuple(values))

    raise ProtocolError(f"unsupported function code 0x{fc:02X}", ILLEGAL_FUNCTION)


def build_request(request: Request) -> bytes:
    if isinstance(request, ReadRequest):
        return bytes([request.fc]) + struct.pack(">HH", request.address, request.count)
    if isinstance(request, WriteSingleRequest):
        return bytes([request.fc]) + struct.pack(">HH", request.address, request.value)
    if request.fc == FC_WRITE_MULTIPLE_COILS:
        byte_count = (request.count + 7) // 8
        payload = bytearray(byte_count)
        for index, bit in enumerate(request.values):
            if bit:
                payload[index // 8] |= 1 << (index % 8)
        return (
            bytes([request.fc])
            + struct.pack(">HHB", request.address, request.count, byte_count)
            + bytes(payload)
        )
    payload = struct.pack(f">{request.count}H", *request.values)
    return (
        bytes([request.fc])
        + struct.pack(">HHB", request.address, request.count, len(payload))
        + payload
    )


def build_read_response(fc: int, values: list[int]) -> bytes:
    if fc in READ_BIT_FUNCTIONS:
        byte_count = (len(values) + 7) // 8
        payload = bytearray(byte_count)
        for index, bit in enumerate(values):
            if bit:
                payload[index // 8] |= 1 << (index % 8)
        return bytes([fc, byte_count]) + bytes(payload)
    payload = struct.pack(f">{len(values)}H", *values)
    return bytes([fc, len(payload)]) + payload


def build_write_response(fc: int, address: int, value: int | None = None, count: int | None = None) -> bytes:
    if fc in (FC_WRITE_SINGLE_COIL, FC_WRITE_SINGLE_REGISTER):
        return bytes([fc]) + struct.pack(">HH", address, value or 0)
    return bytes([fc]) + struct.pack(">HH", address, count or 0)


def build_exception(fc: int, code: int) -> bytes:
    return bytes([(fc | 0x80) & 0xFF, code])


def parse_response(pdu: bytes, expect_fc: int, expect_count: int | None = None) -> Response:
    """Decode a response PDU, validating it against the request it answers."""
    if not pdu:
        raise ProtocolError("empty response PDU")
    fc = pdu[0]
    if fc == ((expect_fc | 0x80) & 0xFF):
        if len(pdu) < 2:
            raise ProtocolError("exception response is truncated")
        raise ProtocolError("exception response", pdu[1])
    if fc != expect_fc:
        raise ProtocolError(f"expected FC{expect_fc:02X} response, got FC{fc:02X}")
    body = pdu[1:]

    if fc in READ_FUNCTIONS:
        if not body:
            raise ProtocolError("read response has no byte count")
        byte_count = body[0]
        payload = body[1:]
        if byte_count != len(payload):
            raise ProtocolError(f"byte count says {byte_count}, payload is {len(payload)} bytes")
        if fc in READ_BIT_FUNCTIONS:
            if expect_count is not None and byte_count != (expect_count + 7) // 8:
                raise ProtocolError(
                    f"byte count {byte_count} does not match quantity {expect_count}"
                )
            return ReadResponse(fc, tuple((payload[i // 8] >> (i % 8)) & 1 for i in range(byte_count * 8)))
        if byte_count % 2:
            raise ProtocolError(f"register byte count {byte_count} is odd")
        values = struct.unpack(f">{byte_count // 2}H", payload)
        return ReadResponse(fc, tuple(values))

    if fc in (FC_WRITE_SINGLE_COIL, FC_WRITE_SINGLE_REGISTER):
        _require_len(body, 4, fc)
        address, value = struct.unpack(">HH", body)
        return WriteResponse(fc, address, value=value)

    if fc in (FC_WRITE_MULTIPLE_COILS, FC_WRITE_MULTIPLE_REGISTERS):
        _require_len(body, 4, fc)
        address, count = struct.unpack(">HH", body)
        return WriteResponse(fc, address, count=count)

    raise ProtocolError(f"unexpected function code 0x{fc:02X} in response")


def is_exception_response(pdu: bytes) -> bool:
    return bool(pdu) and bool(pdu[0] & 0x80)
