"""Function-code dispatch over a four-area data store.

The store is a sparse dict per area, which keeps a 10 000 register device at a
few hundred kilobytes and lets a register map address anything inside the
configured size.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from ..errors import ILLEGAL_DATA_ADDRESS, ILLEGAL_DATA_VALUE, ProtocolError
from . import pdu as pdu_mod
from .pdu import (
    FC_READ_COILS,
    FC_READ_DISCRETE_INPUTS,
    FC_READ_HOLDING_REGISTERS,
    FC_WRITE_MULTIPLE_COILS,
    FC_WRITE_SINGLE_COIL,
    ReadRequest,
    WriteMultipleRequest,
    WriteSingleRequest,
)

AREAS = ("coil", "discrete", "holding", "input")
READ_ONLY_AREAS = ("discrete", "input")
DEFAULT_SIZES = {"coil": 10000, "discrete": 10000, "holding": 10000, "input": 10000}


@dataclass
class DataStore:
    """A Modbus slave data model: coils, discrete inputs, holding and input registers."""

    sizes: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_SIZES))
    _values: dict[str, dict[int, int]] = field(
        default_factory=lambda: {area: {} for area in AREAS}, repr=False
    )
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        for area in AREAS:
            self.sizes.setdefault(area, DEFAULT_SIZES[area])
            self._values.setdefault(area, {})

    # -- validation ------------------------------------------------------------
    def _check(self, area: str, address: int, count: int) -> None:
        if area not in self.sizes:
            raise ProtocolError(f"unknown area {area!r}", ILLEGAL_DATA_ADDRESS)
        if address < 0 or count < 1:
            raise ProtocolError(
                f"invalid range {area}[{address}] + {count}", ILLEGAL_DATA_ADDRESS
            )
        if address + count > self.sizes[area]:
            raise ProtocolError(
                f"{area} range {address}..{address + count - 1} is outside 0..{self.sizes[area] - 1}",
                ILLEGAL_DATA_ADDRESS,
            )

    # -- reads -----------------------------------------------------------------
    def read_bits(self, area: str, address: int, count: int) -> list[int]:
        if area not in ("coil", "discrete"):
            raise ProtocolError(f"{area} is not a bit area", ILLEGAL_DATA_ADDRESS)
        self._check(area, address, count)
        with self._lock:
            values = self._values[area]
            return [1 if values.get(address + offset) else 0 for offset in range(count)]

    def read_registers(self, area: str, address: int, count: int) -> list[int]:
        if area not in ("holding", "input"):
            raise ProtocolError(f"{area} is not a register area", ILLEGAL_DATA_ADDRESS)
        self._check(area, address, count)
        with self._lock:
            values = self._values[area]
            return [values.get(address + offset, 0) & 0xFFFF for offset in range(count)]

    # -- writes ----------------------------------------------------------------
    def write_bits(self, area: str, address: int, values: list[int]) -> None:
        if area != "coil":
            raise ProtocolError(f"area {area!r} is read-only", ILLEGAL_DATA_ADDRESS)
        self._check(area, address, len(values))
        with self._lock:
            for offset, value in enumerate(values):
                self._values[area][address + offset] = 1 if value else 0

    def write_registers(self, area: str, address: int, values: list[int]) -> None:
        if area != "holding":
            raise ProtocolError(f"area {area!r} is read-only", ILLEGAL_DATA_ADDRESS)
        self._check(area, address, len(values))
        with self._lock:
            for offset, value in enumerate(values):
                self._values[area][address + offset] = value & 0xFFFF

    # -- helpers used by the simulator and by tests ----------------------------
    def set_bits(self, area: str, address: int, values: list[int]) -> None:
        """Write bits regardless of the protocol's read-only areas (simulation only)."""
        if area not in ("coil", "discrete"):
            raise ProtocolError(f"{area} is not a bit area", ILLEGAL_DATA_ADDRESS)
        self._check(area, address, len(values))
        with self._lock:
            for offset, value in enumerate(values):
                self._values[area][address + offset] = 1 if value else 0

    def set_register(self, area: str, address: int, value: int) -> None:
        """Write one register regardless of the protocol's read-only areas (simulation only)."""
        if area not in ("holding", "input"):
            raise ProtocolError(f"{area} is not a register area", ILLEGAL_DATA_ADDRESS)
        self._check(area, address, 1)
        with self._lock:
            self._values[area][address] = value & 0xFFFF

    def snapshot(self) -> dict[str, dict[int, int]]:
        with self._lock:
            return {area: dict(values) for area, values in self._values.items()}

    def restore(self, snapshot: dict[str, dict[int, int]]) -> None:
        with self._lock:
            for area in AREAS:
                self._values[area] = dict(snapshot.get(area, {}))

    # -- protocol dispatch -----------------------------------------------------
    def execute(self, request_pdu: bytes) -> bytes:
        """Turn a request PDU into a response PDU, mapping errors to exceptions."""
        fc = request_pdu[0] if request_pdu else 0
        try:
            request = pdu_mod.parse_request(request_pdu)
            return self._dispatch(request)
        except ProtocolError as exc:
            return pdu_mod.build_exception(fc or 0, exc.code)
        except Exception:  # pragma: no cover - defensive: never kill the server
            return pdu_mod.build_exception(fc or 0, 0x04)

    def _dispatch(self, request) -> bytes:
        if isinstance(request, ReadRequest):
            if request.fc in (FC_READ_COILS, FC_READ_DISCRETE_INPUTS):
                area = "coil" if request.fc == FC_READ_COILS else "discrete"
                return pdu_mod.build_read_response(
                    request.fc, self.read_bits(area, request.address, request.count)
                )
            area = "holding" if request.fc == FC_READ_HOLDING_REGISTERS else "input"
            return pdu_mod.build_read_response(
                request.fc, self.read_registers(area, request.address, request.count)
            )

        if isinstance(request, WriteSingleRequest):
            if request.fc == FC_WRITE_SINGLE_COIL:
                self.write_bits("coil", request.address, [1 if request.coil_value else 0])
            else:
                self.write_registers("holding", request.address, [request.value])
            return pdu_mod.build_write_response(
                request.fc, request.address, value=request.value
            )

        if isinstance(request, WriteMultipleRequest):
            if request.fc == FC_WRITE_MULTIPLE_COILS:
                self.write_bits("coil", request.address, list(request.values))
            else:
                self.write_registers("holding", request.address, list(request.values))
            return pdu_mod.build_write_response(
                request.fc, request.address, count=request.count
            )

        raise ProtocolError("unreachable request type", ILLEGAL_DATA_VALUE)
