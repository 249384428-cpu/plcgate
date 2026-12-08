"""A typed Modbus client on top of a transport."""

from __future__ import annotations

from .errors import DeviceException, ProtocolError
from .modbus import pdu as pdu_mod
from .modbus.transport import Transport


class ModbusClient:
    """Reads and writes one unit through any transport.

    The client validates every response against the request it sent, which is
    what makes it usable as the reference implementation in the conformance
    suite: a wrong function code, a truncated payload or a bogus byte count all
    raise :class:`ProtocolError` instead of silently decoding garbage.
    """

    def __init__(self, transport: Transport, unit: int = 1) -> None:
        self.transport = transport
        self.unit = unit

    # -- plumbing --------------------------------------------------------------
    def raw(self, request_pdu: bytes) -> bytes:
        """Send a raw PDU and return the raw response PDU (exceptions included)."""
        return self.transport.request(self.unit, request_pdu)

    def _transact(self, request, expect_count: int | None = None):
        response_pdu = self.raw(pdu_mod.build_request(request))
        if pdu_mod.is_exception_response(response_pdu):
            code = response_pdu[1] if len(response_pdu) > 1 else 0
            raise DeviceException(request.fc, code, _describe(request))
        try:
            return pdu_mod.parse_response(response_pdu, request.fc, expect_count)
        except ProtocolError as exc:
            raise ProtocolError(f"malformed response to {pdu_mod.function_name(request.fc)}: {exc}") from exc

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> ModbusClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- reads -----------------------------------------------------------------
    def read_coils(self, address: int, count: int = 1) -> list[bool]:
        request = pdu_mod.ReadRequest(pdu_mod.FC_READ_COILS, address, count)
        response = self._transact(request, count)
        return [bool(bit) for bit in response.values[:count]]

    def read_discrete_inputs(self, address: int, count: int = 1) -> list[bool]:
        request = pdu_mod.ReadRequest(pdu_mod.FC_READ_DISCRETE_INPUTS, address, count)
        response = self._transact(request, count)
        return [bool(bit) for bit in response.values[:count]]

    def read_holding_registers(self, address: int, count: int = 1) -> list[int]:
        request = pdu_mod.ReadRequest(pdu_mod.FC_READ_HOLDING_REGISTERS, address, count)
        response = self._transact(request, count)
        return list(response.values[:count])

    def read_input_registers(self, address: int, count: int = 1) -> list[int]:
        request = pdu_mod.ReadRequest(pdu_mod.FC_READ_INPUT_REGISTERS, address, count)
        response = self._transact(request, count)
        return list(response.values[:count])

    # -- writes ----------------------------------------------------------------
    def write_coil(self, address: int, value: bool) -> None:
        request = pdu_mod.WriteSingleRequest(
            pdu_mod.FC_WRITE_SINGLE_COIL,
            address,
            pdu_mod.COIL_ON if value else pdu_mod.COIL_OFF,
        )
        self._transact(request)

    def write_register(self, address: int, value: int) -> None:
        request = pdu_mod.WriteSingleRequest(
            pdu_mod.FC_WRITE_SINGLE_REGISTER, address, value & 0xFFFF
        )
        self._transact(request)

    def write_coils(self, address: int, values: list[bool]) -> None:
        request = pdu_mod.WriteMultipleRequest(
            pdu_mod.FC_WRITE_MULTIPLE_COILS, address, tuple(1 if v else 0 for v in values)
        )
        self._transact(request)

    def write_registers(self, address: int, values: list[int]) -> None:
        request = pdu_mod.WriteMultipleRequest(
            pdu_mod.FC_WRITE_MULTIPLE_REGISTERS, address, tuple(v & 0xFFFF for v in values)
        )
        self._transact(request)

    # -- generic area access ---------------------------------------------------
    def read_area(self, area: str, address: int, count: int) -> list[int]:
        """Read a raw area: ``coil``/``discrete`` return 0/1, registers return words."""
        if area in ("coil", "discrete"):
            return [1 if bit else 0 for bit in (
                self.read_coils(address, count)
                if area == "coil"
                else self.read_discrete_inputs(address, count)
            )]
        if area == "holding":
            return self.read_holding_registers(address, count)
        if area == "input":
            return self.read_input_registers(address, count)
        raise ValueError(f"unknown area {area!r}")

    def write_area(self, area: str, address: int, values: list[int]) -> None:
        if area == "coil":
            self.write_coils(address, [bool(value) for value in values])
        elif area == "holding":
            self.write_registers(address, values)
        else:
            raise ValueError(f"area {area!r} is read-only")

    # -- discovery -------------------------------------------------------------
    def probe(self) -> dict[str, str]:
        """Try every supported read function on address 0 and report the result."""
        functions = {
            "coils": pdu_mod.FC_READ_COILS,
            "discrete_inputs": pdu_mod.FC_READ_DISCRETE_INPUTS,
            "holding_registers": pdu_mod.FC_READ_HOLDING_REGISTERS,
            "input_registers": pdu_mod.FC_READ_INPUT_REGISTERS,
        }
        result: dict[str, str] = {}
        for name, fc in functions.items():
            try:
                response = self.raw(pdu_mod.build_request(pdu_mod.ReadRequest(fc, 0, 1)))
            except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
                result[name] = f"error: {exc}"
                continue
            if pdu_mod.is_exception_response(response):
                result[name] = f"exception 0x{response[1]:02X}"
            else:
                result[name] = "ok"
        return result


def _describe(request) -> str:
    if isinstance(request, pdu_mod.ReadRequest):
        return f"address {request.address}, count {request.count}"
    if isinstance(request, pdu_mod.WriteSingleRequest):
        return f"address {request.address}, value 0x{request.value:04X}"
    return f"address {request.address}, {request.count} values"
