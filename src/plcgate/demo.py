"""``plcgate demo``: one process, real Modbus TCP, real policy, real audit.

This exists so a reader can see the whole story without hardware and without
trusting a recording: the numbers printed here come from the run that just
happened, including the conformance suite, which talks to the simulator over a
TCP socket exactly like a PLC would.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import __version__
from .audit import AuditLog
from .client import ModbusClient
from .config import build_stores, parse_device
from .conformance import run_conformance
from .device import TagDevice
from .mcp.server import McpServer
from .modbus.transport import TcpTransport
from .policy.engine import PolicyEngine
from .policy.model import parse_policy
from .server import ModbusServer

DEMO_MAP: dict[str, Any] = {
    "id": "pump-station",
    "name": "Demo pump station",
    "description": "A small water pump station used by plcgate demo",
    "units": [
        {
            "id": 1,
            "name": "Pump station PLC",
            "tags": [
                {"name": "pump_run", "area": "coil", "address": 0, "description": "Pump contactor"},
                {"name": "valve_open", "area": "coil", "address": 1, "description": "Discharge valve"},
                {"name": "alarm_active", "area": "coil", "address": 2, "writable": False},
                {"name": "pump_reset", "area": "coil", "address": 3, "description": "Fault reset"},
                {"name": "pump_healthy", "area": "discrete", "address": 0},
                {
                    "name": "level_setpoint",
                    "area": "holding",
                    "address": 100,
                    "type": "uint16",
                    "scale": 0.01,
                    "unit": "m",
                    "min": 0.5,
                    "max": 6.0,
                },
                {
                    "name": "pump_speed",
                    "area": "holding",
                    "address": 101,
                    "type": "uint16",
                    "scale": 0.1,
                    "unit": "%",
                    "min": 0,
                    "max": 100,
                },
                {
                    "name": "control_mode",
                    "area": "holding",
                    "address": 102,
                    "type": "uint16",
                    "description": "0=manual 1=auto 2=remote",
                },
                {
                    "name": "tank_level",
                    "area": "input",
                    "address": 0,
                    "type": "uint16",
                    "scale": 0.01,
                    "unit": "m",
                },
                {
                    "name": "flow_rate",
                    "area": "input",
                    "address": 1,
                    "type": "uint16",
                    "scale": 0.1,
                    "unit": "m3/h",
                },
                {
                    "name": "motor_current",
                    "area": "input",
                    "address": 2,
                    "type": "uint16",
                    "scale": 0.01,
                    "unit": "A",
                },
                {"name": "total_volume", "area": "input", "address": 3, "type": "uint32", "unit": "m3"},
                {"name": "discharge_pressure", "area": "input", "address": 5, "type": "float32", "unit": "bar"},
            ],
        }
    ],
}

DEMO_POLICY: dict[str, Any] = {
    "version": 1,
    "mode": "enforce",
    "audit": {"reads": False},
    "devices": {
        "pump-station": {
            "units": [1],
            "read": {"areas": ["coil", "discrete", "holding", "input"], "max_count": 125, "max_tags": 64},
            "write": {
                "allow": ["pump_run", "valve_open", "level_setpoint", "pump_speed", "control_mode"],
                "deny": ["*_reset"],
                "require_confirm": True,
                "max_registers": 4,
                "rate_limit": {"count": 6, "per_seconds": 10},
                "limits": {
                    "level_setpoint": {"min": 0.5, "max": 6.0},
                    "pump_speed": {"min": 0, "max": 100},
                    "control_mode": {"values": [0, 1, 2]},
                },
            },
            "interlocks": [
                {
                    "writing": "pump_run",
                    "require_tag": "valve_open",
                    "op": "equals",
                    "value": True,
                    "message": "open the discharge valve before starting the pump",
                }
            ],
        }
    },
}


class _Steps:
    def __init__(self, out) -> None:
        self.out = out
        self.total = 9
        self.index = 0
        self.results: list[dict[str, Any]] = []

    def start(self, title: str) -> None:
        self.index += 1
        print(f"[{self.index}/{self.total}] {title}", file=self.out, flush=True)

    def detail(self, text: str) -> None:
        for line in text.splitlines():
            print(f"      {line}", file=self.out, flush=True)

    def record(self, name: str, ok: bool, detail: str) -> None:
        self.results.append({"step": name, "ok": ok, "detail": detail})


def run_demo(json_path: str | Path | None = None, out=None) -> int:
    out = out or sys.stdout
    device = parse_device(DEMO_MAP, "demo")
    policy = parse_policy(DEMO_POLICY, "demo")
    stores = build_stores(device)
    store = stores[1]

    # A plant at rest: pump off, valve closed, tank two thirds full.
    store.set_bits("coil", 0, [0, 0, 0, 0])
    store.set_register("holding", 100, 420)
    store.set_register("holding", 101, 0)
    store.set_register("input", 0, 420)
    store.set_register("input", 1, 0)
    store.set_register("input", 2, 0)

    steps = _Steps(out)
    print(f"plcgate {__version__} demo - real Modbus TCP, real policy, real audit", file=out)
    print("", file=out)

    server = ModbusServer(stores, host="127.0.0.1", port=0)
    port = server.start()
    transport = TcpTransport("127.0.0.1", port, timeout=3.0)
    audit_dir = Path(tempfile.mkdtemp(prefix="plcgate-demo-"))
    audit = AuditLog(audit_dir / "audit.jsonl")
    engine = PolicyEngine(policy, audit=audit, lockout_path=audit_dir / "lockout.flag")
    mcp = McpServer(
        {device.id: TagDevice.remote(device, transport)},
        engine,
        audit=audit,
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        actor="demo-agent",
    )
    failures = 0
    try:
        steps.start(f"simulator: {device.id} unit 1, {device.tag_count} tags on 127.0.0.1:{port}")
        steps.detail(f"framing MBAP, store {len(stores)} unit(s), audit {audit.path}")

        steps.start("conformance over TCP")
        report = run_conformance(ModbusClient(transport, 1), unit=1, address_base=9000)
        steps.detail(
            f"{report.passed} passed, {report.failed} failed, {report.skipped} skipped "
            f"in {time.time() - report.started_at:.3f}s"
        )
        steps.record("conformance", report.ok, f"{report.passed}/{len(report.results)}")
        if not report.ok:
            failures += 1
            for result in report.results:
                if result.status == "fail":
                    steps.detail(f"FAIL {result.name}: {result.detail}")

        steps.start("MCP handshake")
        init = _call(mcp, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "demo"}}, 1)
        tools = _call(mcp, "tools/list", {}, 2)
        tool_count = len(tools["result"]["tools"])
        steps.detail(
            f"protocol {init['result']['protocolVersion']}, server {init['result']['serverInfo']['version']}, "
            f"{tool_count} tools"
        )
        steps.record("mcp", tool_count == 9, f"{tool_count} tools")
        if tool_count != 9:
            failures += 1

        steps.start("read tags through the policy engine")
        read = _call(
            mcp,
            "tools/call",
            {
                "name": "plc_read_tags",
                "arguments": {"device": "pump-station", "tags": ["tank_level", "pump_run", "valve_open", "flow_rate"]},
            },
            3,
        )
        steps.detail(_text(read))
        readings = read["result"]["structuredContent"]["readings"]
        ok = len(readings) == 4 and readings[0]["value"] == 4.2
        steps.record("read_tags", ok, f"{len(readings)} readings")
        if not ok:
            failures += 1

        steps.start("start the pump while the valve is closed")
        denied = _call(
            mcp,
            "tools/call",
            {"name": "plc_write_tag", "arguments": {"device": "pump-station", "tag": "pump_run", "value": True}},
            4,
        )
        steps.detail(_text(denied))
        ok = denied["result"]["isError"] and denied["result"]["structuredContent"]["decision"]["code"] == "interlock_failed"
        steps.record("interlock", ok, _code(denied))
        if not ok:
            failures += 1

        steps.start("open the valve: confirmation required, then executed")
        first = _call(
            mcp,
            "tools/call",
            {"name": "plc_write_tag", "arguments": {"device": "pump-station", "tag": "valve_open", "value": True}},
            5,
        )
        steps.detail(_text(first))
        decision = first["result"]["structuredContent"]["decision"]
        token = (decision.get("confirm") or {}).get("token", "")
        ticket_ok = decision["status"] == "confirmation_required" and bool(token)
        steps.record("confirmation_required", ticket_ok, decision["status"])

        second = _call(
            mcp,
            "tools/call",
            {
                "name": "plc_write_tag",
                "arguments": {
                    "device": "pump-station",
                    "tag": "valve_open",
                    "value": True,
                    "confirm": True,
                    "confirm_token": token,
                    "reason": "operator approved: fill the tank",
                },
            },
            6,
        )
        steps.detail(_text(second))
        result = second["result"]["structuredContent"].get("result") or {}
        ok = bool(result.get("verified"))
        steps.record("write_executed", ok, f"verified={result.get('verified')}")
        if not (ticket_ok and ok):
            failures += 1

        steps.start("pump start now that the interlock holds")
        pump_first = _call(
            mcp,
            "tools/call",
            {"name": "plc_write_tag", "arguments": {"device": "pump-station", "tag": "pump_run", "value": True}},
            7,
        )
        pump_decision = pump_first["result"]["structuredContent"]["decision"]
        pump_token = (pump_decision.get("confirm") or {}).get("token", "")
        pump_second = _call(
            mcp,
            "tools/call",
            {
                "name": "plc_write_tag",
                "arguments": {
                    "device": "pump-station",
                    "tag": "pump_run",
                    "value": True,
                    "confirm": True,
                    "confirm_token": pump_token,
                    "reason": "operator approved: start the pump",
                },
            },
            8,
        )
        steps.detail(_text(pump_second))
        pump_result = pump_second["result"]["structuredContent"].get("result") or {}
        ok = bool(pump_result.get("verified"))
        steps.record("pump_start", ok, f"verified={pump_result.get('verified')}")
        if not ok:
            failures += 1

        steps.start("try to write a read-only tag")
        readonly = _call(
            mcp,
            "tools/call",
            {"name": "plc_write_tag", "arguments": {"device": "pump-station", "tag": "tank_level", "value": 5.0}},
            9,
        )
        steps.detail(_text(readonly))
        ok = readonly["result"]["isError"] and _code(readonly) == "tag_read_only"
        steps.record("read_only_refused", ok, _code(readonly))
        if not ok:
            failures += 1

        steps.start("verify the audit chain")
        verify = _call(mcp, "tools/call", {"name": "plc_audit_verify", "arguments": {"tail": 3}}, 10)
        steps.detail(_text(verify))
        verification = verify["result"]["structuredContent"]["verification"]
        ok = bool(verification["ok"]) and verification["entries"] >= 6
        steps.record("audit", ok, f"{verification['entries']} entries")
        if not ok:
            failures += 1

        stats = server.stats.snapshot()
        print("", file=out)
        print(
            f"done: {report.passed}/{len(report.results)} conformance checks, "
            f"{stats['requests']} Modbus requests, {verification['entries']} audit entries, "
            f"{failures} failure(s)",
            file=out,
        )
        uptime = time.time() - report.started_at
        print(f"elapsed: {uptime:.2f}s", file=out)
    finally:
        transport.close()
        server.stop()

    if json_path:
        Path(json_path).write_text(
            json.dumps(
                {
                    "ok": failures == 0,
                    "version": __version__,
                    "steps": steps.results,
                    "conformance": report.to_dict(),
                    "server": server.stats.snapshot(),
                    "audit": {"path": str(audit.path), "verification": AuditLog.verify(audit.path).to_dict()},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0 if failures == 0 else 1


def _call(mcp: McpServer, method: str, params: dict[str, Any], msg_id: int) -> dict[str, Any]:
    response = mcp.handle_message({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
    assert response is not None
    return response


def _text(response: dict[str, Any]) -> str:
    try:
        return response["result"]["content"][0]["text"]
    except (KeyError, IndexError):
        return json.dumps(response.get("error", response), ensure_ascii=False)


def _code(response: dict[str, Any]) -> str:
    try:
        return str(response["result"]["structuredContent"]["decision"]["code"])
    except (KeyError, TypeError):
        return "unknown"


__all__ = ["DEMO_MAP", "DEMO_POLICY", "run_demo"]
