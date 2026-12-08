"""A Modbus conformance suite that can be pointed at any TCP device.

The point is not to certify a PLC (that needs the certification suite) but to
catch the mistakes that actually break integrations: exception codes that are
not sent, byte counts that lie, writes that do not read back, a server that
dies on a malformed frame. It doubles as the end-to-end test for plcgate's own
simulator: ``plcgate conformance`` against it must be green.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .client import ModbusClient
from .errors import DeviceException, ProtocolError
from .modbus import pdu as pdu_mod


class _Skip(Exception):
    pass


@dataclass(frozen=True)
class CheckResult:
    id: str
    name: str
    status: str
    detail: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "duration_ms": round(self.duration_ms, 3),
        }


@dataclass
class Report:
    unit: int
    target: str
    results: list[CheckResult] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    address_base: int = 9000

    @property
    def passed(self) -> int:
        return sum(1 for result in self.results if result.status == "pass")

    @property
    def failed(self) -> int:
        return sum(1 for result in self.results if result.status == "fail")

    @property
    def skipped(self) -> int:
        return sum(1 for result in self.results if result.status == "skip")

    @property
    def ok(self) -> bool:
        return self.failed == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "unit": self.unit,
            "address_base": self.address_base,
            "ok": self.ok,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "duration_s": round(time.time() - self.started_at, 3),
            "checks": [result.to_dict() for result in self.results],
        }

    def text(self) -> str:
        width = max(len(result.name) for result in self.results) if self.results else 20
        lines = [f"plcgate conformance  target={self.target}  unit={self.unit}"]
        for result in self.results:
            mark = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[result.status]
            lines.append(f"  {mark}  {result.name:<{width}}  {result.detail}")
        lines.append(
            f"{self.passed} passed, {self.failed} failed, {self.skipped} skipped "
            f"in {time.time() - self.started_at:.3f}s"
        )
        return "\n".join(lines)


def run_conformance(client: ModbusClient, unit: int = 1, address_base: int = 9000) -> Report:
    report = Report(unit=unit, target=_describe_target(client), address_base=address_base)
    checks: list[tuple[str, str, Callable[[], str]]] = [
        ("read_holding", "read holding registers", lambda: _read_holding(client, address_base)),
        ("read_input", "read input registers", lambda: _read_input(client, address_base)),
        ("read_coils", "read coils", lambda: _read_coils(client, address_base)),
        ("read_discrete", "read discrete inputs", lambda: _read_discrete(client, address_base)),
        ("write_register", "write single register", lambda: _write_register(client, address_base)),
        ("write_coil", "write single coil", lambda: _write_coil(client, address_base)),
        (
            "write_multi_registers",
            "write multiple registers",
            lambda: _write_registers(client, address_base + 4),
        ),
        ("write_multi_coils", "write multiple coils", lambda: _write_coils(client, address_base + 8)),
        ("illegal_function", "illegal function -> 01", lambda: _illegal_function(client)),
        ("illegal_address", "illegal address -> 02", lambda: _illegal_address(client)),
        ("count_zero", "quantity 0 -> 03", lambda: _count_zero(client)),
        ("count_too_large", "quantity 126 -> 03", lambda: _count_too_large(client)),
        ("coil_bad_value", "FC05 value 0x1234 -> 03", lambda: _coil_bad_value(client)),
        ("fc16_byte_count", "FC16 byte count mismatch -> 03", lambda: _fc16_byte_count(client)),
        ("fc15_byte_count", "FC15 byte count mismatch -> 03", lambda: _fc15_byte_count(client)),
        ("truncated_pdu", "truncated PDU -> 03", lambda: _truncated_pdu(client)),
        ("survives_bad_frames", "server survives malformed frames", lambda: _survives(client, address_base)),
        ("stability", "100 sequential reads", lambda: _stability(client, address_base)),
    ]
    for check_id, name, runner in checks:
        started = time.perf_counter()
        try:
            detail = runner()
            status = "pass"
        except _Skip as exc:
            status, detail = "skip", str(exc)
        except Exception as exc:  # noqa: BLE001 - a check reports, never aborts the run
            status, detail = "fail", f"{type(exc).__name__}: {exc}"
        report.results.append(
            CheckResult(check_id, name, status, detail, (time.perf_counter() - started) * 1000)
        )
    return report


# -- individual checks ---------------------------------------------------------
def _ensure_base(client: ModbusClient, base: int) -> None:
    try:
        client.read_holding_registers(base, 1)
    except DeviceException as exc:
        raise _Skip(f"address {base} is not readable (exception 0x{exc.code:02X}); try --address") from None
    except ProtocolError as exc:
        raise _Skip(f"cannot read address {base}: {exc}") from None


def _read_holding(client: ModbusClient, base: int) -> str:
    values = client.read_holding_registers(base, 4)
    if len(values) != 4:
        raise AssertionError(f"asked for 4 registers, got {len(values)}")
    return f"4 registers: {values}"


def _read_input(client: ModbusClient, base: int) -> str:
    values = client.read_input_registers(base, 2)
    return f"2 registers: {values}"


def _read_coils(client: ModbusClient, base: int) -> str:
    values = client.read_coils(base, 8)
    return f"8 coils: {''.join('1' if value else '0' for value in values)}"


def _read_discrete(client: ModbusClient, base: int) -> str:
    values = client.read_discrete_inputs(base, 8)
    return f"8 inputs: {''.join('1' if value else '0' for value in values)}"


def _write_register(client: ModbusClient, base: int) -> str:
    _ensure_base(client, base)
    value = 0x1234
    client.write_register(base, value)
    if client.read_holding_registers(base, 1)[0] != value:
        raise AssertionError("written value does not read back")
    if client.raw(pdu_mod.build_request(pdu_mod.ReadRequest(3, base, 1)))[1] not in (2,):
        raise AssertionError("read response has an unexpected byte count")
    return f"0x{value:04X} echoed and verified"


def _write_coil(client: ModbusClient, base: int) -> str:
    _ensure_base(client, base)
    client.write_coil(base + 1, True)
    if not client.read_coils(base + 1, 1)[0]:
        raise AssertionError("coil did not turn on")
    client.write_coil(base + 1, False)
    if client.read_coils(base + 1, 1)[0]:
        raise AssertionError("coil did not turn off")
    return "on then off, both verified"


def _write_registers(client: ModbusClient, base: int) -> str:
    _ensure_base(client, base)
    values = [0x1111, 0x2222, 0x3333, 0x4444]
    client.write_registers(base, values)
    if client.read_holding_registers(base, 4) != values:
        raise AssertionError("written block does not read back")
    return f"{len(values)} registers verified"


def _write_coils(client: ModbusClient, base: int) -> str:
    _ensure_base(client, base)
    values = [True, False, True, True, False, False, True, False, True, True]
    client.write_coils(base, values)
    if client.read_coils(base, len(values)) != values:
        raise AssertionError("written coils do not read back")
    return f"{len(values)} coils verified"


def _illegal_function(client: ModbusClient) -> str:
    response = client.raw(bytes([0x41, 0x00, 0x00, 0x00, 0x01]))
    if not pdu_mod.is_exception_response(response):
        raise AssertionError(f"expected an exception PDU, got {response.hex()}")
    if response[0] != 0xC1:
        raise AssertionError(f"exception function code is 0x{response[0]:02X}, expected 0xC1")
    if response[1] != 0x01:
        raise AssertionError(f"expected ILLEGAL_FUNCTION (0x01), got 0x{response[1]:02X}")
    return "answered 0xC1/0x01"


def _illegal_address(client: ModbusClient) -> str:
    response = client.raw(pdu_mod.build_request(pdu_mod.ReadRequest(3, 65000, 10)))
    return _expect_code(response, 0x02)


def _count_zero(client: ModbusClient) -> str:
    response = client.raw(bytes([0x03, 0x00, 0x00, 0x00, 0x00]))
    return _expect_code(response, 0x03)


def _count_too_large(client: ModbusClient) -> str:
    data = bytes([0x03]) + (0).to_bytes(2, "big") + (126).to_bytes(2, "big")
    return _expect_code(client.raw(data), 0x03)


def _coil_bad_value(client: ModbusClient) -> str:
    data = bytes([0x05, 0x00, 0x00, 0x12, 0x34])
    return _expect_code(client.raw(data), 0x03)


def _fc16_byte_count(client: ModbusClient) -> str:
    data = bytes([0x10, 0x00, 0x00, 0x00, 0x01, 0x04, 0x00, 0x01, 0x00, 0x02])
    return _expect_code(client.raw(data), 0x03)


def _fc15_byte_count(client: ModbusClient) -> str:
    data = bytes([0x0F, 0x00, 0x00, 0x00, 0x0A, 0x01, 0xFF])
    return _expect_code(client.raw(data), 0x03)


def _truncated_pdu(client: ModbusClient) -> str:
    response = client.raw(bytes([0x03, 0x00, 0x00]))
    return _expect_code(response, 0x03)


def _survives(client: ModbusClient, base: int) -> str:
    _ensure_base(client, base)
    junk_frames = (bytes([0x00]), bytes([0x03]), bytes([0x10, 0x00]), bytes([0x00] * 8))
    for junk in junk_frames:
        with contextlib.suppress(ProtocolError, DeviceException):
            client.raw(junk)
    values = client.read_holding_registers(base, 1)
    return f"answered a read after {len(junk_frames)} malformed frames: {values}"


def _stability(client: ModbusClient, base: int) -> str:
    _ensure_base(client, base)
    started = time.perf_counter()
    for _ in range(100):
        client.read_holding_registers(base, 2)
    elapsed = time.perf_counter() - started
    return f"100 reads in {elapsed * 1000:.1f} ms ({100 / elapsed:.0f} req/s)"


def _expect_code(response: bytes, code: int) -> str:
    if not pdu_mod.is_exception_response(response):
        raise AssertionError(f"expected exception 0x{code:02X}, got a normal response {response.hex()}")
    if response[1] != code:
        raise AssertionError(f"expected exception 0x{code:02X}, got 0x{response[1]:02X}")
    return f"exception 0x{code:02X} as expected"


def _describe_target(client: ModbusClient) -> str:
    transport = client.transport
    host = getattr(transport, "host", None)
    port = getattr(transport, "port", None)
    if host is not None and port is not None:
        return f"{host}:{port}"
    return type(transport).__name__


__all__ = ["CheckResult", "Report", "run_conformance"]
