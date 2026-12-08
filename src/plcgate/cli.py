"""Command line interface.

Every subcommand is also a small building block: ``serve`` for the simulator,
``mcp`` for the agent bridge, ``conformance`` for a device acceptance test,
``audit``/``lockout`` for the operator. Nothing here needs a third party
package.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__
from .audit import AuditLog
from .client import ModbusClient
from .config import build_stores, load_map
from .conformance import run_conformance
from .device import TagDevice
from .errors import ConfigError, PlcgateError
from .faults import FaultInjector
from .mcp.server import McpServer
from .modbus.crc import crc16
from .modbus.transport import TcpTransport, Transport, transport_from_url
from .model import DeviceConfig
from .policy.engine import PolicyEngine
from .policy.model import MODES, PolicyDocument, load_policy
from .server import ModbusServer
from .sim import PatternEngine, patterns_from_device

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PlcgateError as exc:
        print(f"plcgate: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plcgate",
        description=(
            "A safety gate between AI agents and Modbus/PLC devices, with a "
            "fault-injecting simulator and a protocol conformance suite."
        ),
    )
    parser.add_argument("--version", action="version", version=f"plcgate {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    # serve --------------------------------------------------------------------
    serve = sub.add_parser("serve", help="run the Modbus simulator")
    serve.add_argument("--config", action="append", required=True, help="register map (JSON), repeatable")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=5020, help="0 picks a free port")
    serve.add_argument("--framing", choices=("mbap", "rtu"), default="mbap")
    serve.add_argument("--faults", help="fault injection rules (JSON)")
    serve.add_argument("--seed", type=int, default=0, help="seed for reproducible faults")
    serve.add_argument("--dynamics", action="store_true", help="run the simulation patterns")
    serve.add_argument("--duration", type=float, help="stop after N seconds (for CI)")
    serve.add_argument("--stats", action="store_true", help="print server statistics on exit")
    serve.add_argument("--quiet", action="store_true")
    serve.set_defaults(func=cmd_serve)

    # mcp ----------------------------------------------------------------------
    mcp = sub.add_parser("mcp", help="run the MCP bridge on stdio")
    mcp.add_argument("--config", action="append", required=True, help="register map (JSON), repeatable")
    mcp.add_argument("--target", help="tcp://host:port or rtu://host:port (overrides the map)")
    mcp.add_argument("--policy", help="policy file (JSON); without it every write is refused")
    mcp.add_argument("--audit", help="audit log path (JSON Lines)")
    mcp.add_argument("--lockout-file", help="lockout flag path")
    mcp.add_argument("--actor", default="agent", help="name recorded in the audit log")
    mcp.add_argument("--mode", choices=MODES, help="override the policy mode")
    mcp.add_argument("--simulate", action="store_true", help="keep the registers in-process, no socket")
    mcp.add_argument("--dynamics", action="store_true", help="animate registers in --simulate mode")
    mcp.set_defaults(func=cmd_mcp)

    # read ---------------------------------------------------------------------
    read = sub.add_parser("read", help="read a raw Modbus area")
    read.add_argument("--target", required=True, help="tcp://host:port")
    read.add_argument("--unit", type=int, default=1)
    read.add_argument("--area", choices=("coil", "discrete", "holding", "input"), default="holding")
    read.add_argument("--address", type=int, required=True)
    read.add_argument("--count", type=int, default=1)
    read.add_argument("--timeout", type=float, default=2.0)
    read.add_argument("--json", action="store_true")
    read.set_defaults(func=cmd_read)

    # write --------------------------------------------------------------------
    write = sub.add_parser("write", help="write raw coils or registers")
    write.add_argument("--target", required=True)
    write.add_argument("--unit", type=int, default=1)
    write.add_argument("--area", choices=("coil", "holding"), default="holding")
    write.add_argument("--address", type=int, required=True)
    write.add_argument("--value", nargs="+", required=True, help="0/1 for coils, integers for registers")
    write.add_argument("--timeout", type=float, default=2.0)
    write.add_argument("--yes", action="store_true", help="required: confirms an unguarded write")
    write.set_defaults(func=cmd_write)

    # scan ---------------------------------------------------------------------
    scan = sub.add_parser("scan", help="discover units on a Modbus TCP server")
    scan.add_argument("--host", default="127.0.0.1")
    scan.add_argument("--port", type=int, default=502)
    scan.add_argument("--start", type=int, default=1)
    scan.add_argument("--end", type=int, default=247)
    scan.add_argument("--timeout", type=float, default=0.4)
    scan.add_argument("--json", action="store_true")
    scan.set_defaults(func=cmd_scan)

    # conformance --------------------------------------------------------------
    conf = sub.add_parser("conformance", help="run the Modbus conformance suite")
    conf.add_argument("--host", default="127.0.0.1")
    conf.add_argument("--port", type=int, default=502)
    conf.add_argument("--unit", type=int, default=1)
    conf.add_argument("--address", type=int, default=9000, help="scratch address for writes")
    conf.add_argument("--timeout", type=float, default=2.0)
    conf.add_argument("--json", dest="json_path", help="write the report to this file")
    conf.add_argument("--quiet", action="store_true")
    conf.set_defaults(func=cmd_conformance)

    # tags ---------------------------------------------------------------------
    tags = sub.add_parser("tags", help="print a register map as a table")
    tags.add_argument("--config", action="append", required=True)
    tags.add_argument("--json", action="store_true")
    tags.set_defaults(func=cmd_tags)

    # audit --------------------------------------------------------------------
    audit = sub.add_parser("audit", help="verify or read the audit log")
    audit_sub = audit.add_subparsers(dest="audit_command", required=True)
    audit_verify = audit_sub.add_parser("verify", help="verify the hash chain")
    audit_verify.add_argument("--path", required=True)
    audit_verify.add_argument("--json", action="store_true")
    audit_verify.set_defaults(func=cmd_audit_verify)
    audit_tail = audit_sub.add_parser("tail", help="show the last entries")
    audit_tail.add_argument("--path", required=True)
    audit_tail.add_argument("-n", "--lines", type=int, default=10)
    audit_tail.set_defaults(func=cmd_audit_tail)

    # lockout ------------------------------------------------------------------
    lockout = sub.add_parser("lockout", help="operator control of the write lockout")
    lockout_sub = lockout.add_subparsers(dest="lockout_command", required=True)
    for name, help_text in (
        ("set", "create the lockout flag"),
        ("clear", "remove the lockout flag"),
        ("status", "show the lockout state"),
    ):
        command = lockout_sub.add_parser(name, help=help_text)
        command.add_argument("--path", required=True)
        if name == "set":
            command.add_argument("--reason", default="manual lockout by operator")
    lockout_sub.choices["set"].set_defaults(func=cmd_lockout_set)
    lockout_sub.choices["clear"].set_defaults(func=cmd_lockout_clear)
    lockout_sub.choices["status"].set_defaults(func=cmd_lockout_status)

    # doctor / demo ------------------------------------------------------------
    doctor = sub.add_parser("doctor", help="self check the installation")
    doctor.set_defaults(func=cmd_doctor)
    demo = sub.add_parser("demo", help="run an end-to-end demo with real output")
    demo.add_argument("--json", dest="json_path", help="write the demo report to a file")
    demo.set_defaults(func=cmd_demo)

    return parser


# -- helpers -------------------------------------------------------------------
def _load_devices(paths: Sequence[str]) -> list[DeviceConfig]:
    return [load_map(path) for path in paths]


def _merge_stores(devices: Sequence[DeviceConfig]) -> tuple[dict[int, Any], dict[str, dict[int, Any]]]:
    """Build one store per unit, keeping the per-device view for the simulator."""
    from .modbus.datastore import DataStore

    by_device: dict[str, dict[int, DataStore]] = {}
    units: dict[int, DataStore] = {}
    for device in devices:
        stores = build_stores(device)
        by_device[device.id] = stores
        for unit_id, store in stores.items():
            if unit_id in units:
                raise ConfigError(
                    f"unit id {unit_id} is defined by more than one --config; "
                    "unit ids must be unique per server"
                )
            units[unit_id] = store
    return units, by_device


def _print_devices(devices: Sequence[DeviceConfig]) -> None:
    for device in devices:
        print(f"{device.id}: {device.name} ({device.tag_count} tags)")
        for unit in device.units.values():
            print(f"  unit {unit.id} {unit.name}")


# -- commands ------------------------------------------------------------------
def cmd_serve(args: argparse.Namespace) -> int:
    devices = _load_devices(args.config)
    units, stores_by_device = _merge_stores(devices)
    faults = FaultInjector.from_json(args.faults) if args.faults else None
    server = ModbusServer(
        units,
        host=args.host,
        port=args.port,
        framing=args.framing,
        faults=FaultInjector(faults.rules, seed=args.seed) if faults else None,
    )
    pattern_engines: list[PatternEngine] = []
    if args.dynamics:
        for device in devices:
            patterns, interval = patterns_from_device(device)
            if patterns:
                engine = PatternEngine(stores_by_device[device.id], patterns, interval, seed=args.seed)
                pattern_engines.append(engine)
    port = server.start()
    for engine in pattern_engines:
        engine.start()
    if not args.quiet:
        unit_list = ", ".join(str(unit) for unit in sorted(units))
        print(f"plcgate {__version__} serving {args.framing} on {args.host}:{port} (units {unit_list})")
        if faults:
            print(f"fault rules: {', '.join(rule.name for rule in faults.rules)}")
        if pattern_engines:
            print(f"dynamics: {sum(len(engine.patterns) for engine in pattern_engines)} patterns")
        print("Ctrl+C to stop", flush=True)
    try:
        if args.duration:
            time.sleep(args.duration)
            if not args.quiet:
                print(json.dumps(server.stats.snapshot(), indent=2))
        else:
            server.serve_forever()
    finally:
        for engine in pattern_engines:
            engine.stop()
        server.stop()
        if args.stats:
            print(json.dumps(server.stats.snapshot(), indent=2))
    return EXIT_OK


def cmd_mcp(args: argparse.Namespace) -> int:
    transports: dict[str, Transport] = {}
    devices: dict[str, TagDevice] = {}
    pattern_engines: list[PatternEngine] = []
    for path in args.config:
        config = load_map(path)
        if args.simulate:
            device = TagDevice.local(config)
            if args.dynamics:
                patterns, interval = patterns_from_device(config)
                if patterns:
                    engine = PatternEngine(device.stores, patterns, interval)
                    pattern_engines.append(engine)
        else:
            target = config.target or args.target
            if not target:
                raise ConfigError(
                    f"{path}: no target in the map and --target was not given "
                    "(or pass --simulate for an in-process device)"
                )
            if target not in transports:
                transports[target] = transport_from_url(target)
            device = TagDevice.remote(config, transports[target])
        devices[config.id] = device

    document = load_policy(args.policy) if args.policy else PolicyDocument.default()
    if args.mode:
        document = replace(document, mode=args.mode)
    audit = AuditLog(args.audit) if args.audit else None
    engine = PolicyEngine(document, audit=audit, lockout_path=args.lockout_file)
    for pattern_engine in pattern_engines:
        pattern_engine.start()
    server = McpServer(devices, engine, audit=audit, actor=args.actor)
    print(
        f"plcgate {__version__} mcp: {len(devices)} device(s), mode={document.mode}, "
        f"policy={document.source}, audit={args.audit or 'off'}",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        for pattern_engine in pattern_engines:
            pattern_engine.stop()
        for device in devices.values():
            device.close()
    return EXIT_OK


def cmd_read(args: argparse.Namespace) -> int:
    with transport_from_url(args.target, args.timeout) as transport:
        client = ModbusClient(transport, args.unit)
        values = client.read_area(args.area, args.address, args.count)
    if args.json:
        print(
            json.dumps(
                {
                    "target": args.target,
                    "unit": args.unit,
                    "area": args.area,
                    "address": args.address,
                    "count": args.count,
                    "values": values,
                },
                indent=2,
            )
        )
    else:
        print(", ".join(str(value) for value in values))
    return EXIT_OK


def cmd_write(args: argparse.Namespace) -> int:
    if not args.yes:
        print(
            "plcgate: refusing to write without --yes; the CLI is unguarded by design, "
            "use the MCP bridge for policy-checked writes",
            file=sys.stderr,
        )
        return EXIT_USAGE
    values = _parse_values(args.area, args.value)
    with transport_from_url(args.target, args.timeout) as transport:
        client = ModbusClient(transport, args.unit)
        client.write_area(args.area, args.address, values)
    print(f"wrote {len(values)} {args.area} value(s) at {args.address}")
    return EXIT_OK


def cmd_scan(args: argparse.Namespace) -> int:
    found: list[dict[str, Any]] = []
    for unit in range(args.start, args.end + 1):
        transport = TcpTransport(args.host, args.port, args.timeout)
        client = ModbusClient(transport, unit)
        try:
            probe = client.probe()
        except PlcgateError:
            transport.close()
            continue
        responsive = any(value == "ok" for value in probe.values()) or any(
            value.startswith("exception") for value in probe.values()
        )
        if responsive:
            found.append({"unit": unit, "probe": probe})
        transport.close()
    if args.json:
        print(json.dumps(found, indent=2))
    else:
        if not found:
            print("no units answered")
        for item in found:
            summary = ", ".join(f"{name}={value}" for name, value in item["probe"].items())
            print(f"unit {item['unit']:>3}: {summary}")
    return EXIT_OK


def cmd_conformance(args: argparse.Namespace) -> int:
    transport = TcpTransport(args.host, args.port, args.timeout)
    client = ModbusClient(transport, args.unit)
    try:
        report = run_conformance(client, args.unit, args.address)
    finally:
        transport.close()
    if not args.quiet:
        print(report.text())
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        if not args.quiet:
            print(f"report written to {args.json_path}")
    return EXIT_OK if report.ok else EXIT_FAIL


def cmd_tags(args: argparse.Namespace) -> int:
    for device in _load_devices(args.config):
        if args.json:
            local = TagDevice.local(device)
            print(
                json.dumps(
                    {
                        device.id: {
                            unit.id: local.map_document(unit.id) for unit in device.units.values()
                        }
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            continue
        print(f"{device.id}: {device.name} ({device.tag_count} tags)")
        for unit in device.units.values():
            print(f"  unit {unit.id} {unit.name}")
            for tag in unit.tags_in("coil") + unit.tags_in("discrete") + unit.tags_in("holding") + unit.tags_in("input"):
                access = "rw" if tag.writable else "ro"
                scaling = f" x{tag.scale}" if tag.scale != 1 else ""
                print(
                    f"    {tag.name:<24} {tag.area}[{tag.address}] {tag.type}{scaling} "
                    f"{tag.unit} ({access}) {tag.description}"
                )
    return EXIT_OK


def cmd_audit_verify(args: argparse.Namespace) -> int:
    report = AuditLog.verify(args.path)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.message)
        if not report.ok:
            print(f"first bad entry: {report.broken_at}", file=sys.stderr)
    return EXIT_OK if report.ok else EXIT_FAIL


def cmd_audit_tail(args: argparse.Namespace) -> int:
    for entry in AuditLog(args.path).tail(args.lines):
        print(json.dumps(entry, ensure_ascii=False))
    return EXIT_OK


def cmd_lockout_set(args: argparse.Namespace) -> int:
    path = Path(args.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(args.reason + "\n", encoding="utf-8")
    print(f"lockout active at {path}: {args.reason}")
    return EXIT_OK


def cmd_lockout_clear(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if path.exists():
        path.unlink()
        print(f"lockout cleared at {path}")
    else:
        print(f"no lockout flag at {path}")
    return EXIT_OK


def cmd_lockout_status(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if path.exists():
        print(f"LOCKED: {path.read_text(encoding='utf-8').strip()}")
        return EXIT_OK
    print(f"clear: {path} does not exist")
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []
    checks.append(("python >= 3.10", sys.version_info >= (3, 10), platform.python_version()))
    checks.append(("crc16 check value", crc16(b"123456789") == 0x4B37, hex(crc16(b"123456789"))))

    from .modbus import pdu as pdu_mod

    frame = pdu_mod.build_request(pdu_mod.ReadRequest(3, 7, 2))
    checks.append(("PDU round trip", frame == bytes.fromhex("0300070002"), frame.hex()))

    try:
        import serial  # type: ignore[import-not-found]  # noqa: F401

        checks.append(("pyserial (RTU over COM)", True, "installed"))
    except ImportError:
        checks.append(("pyserial (RTU over COM)", True, "not installed, optional"))

    try:
        import yaml  # type: ignore[import-not-found]  # noqa: F401

        checks.append(("PyYAML (YAML maps)", True, "installed"))
    except ImportError:
        checks.append(("PyYAML (YAML maps)", True, "not installed, optional"))

    default = PolicyDocument.default()
    writable = default.device("anything") is not None and default.device("anything").write.allows("x")  # type: ignore[union-attr]
    checks.append(("default policy refuses writes", not writable, "fail closed"))

    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<32} {detail}")
    failures = sum(1 for _, ok, _ in checks if not ok)
    print(f"{len(checks) - failures}/{len(checks)} checks passed")
    return EXIT_OK if failures == 0 else EXIT_FAIL


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    return run_demo(json_path=args.json_path)


def _parse_values(area: str, raw_values: Sequence[str]) -> list[int]:
    values: list[int] = []
    for raw in raw_values:
        text = str(raw).strip().lower()
        if area == "coil":
            if text in ("1", "true", "on", "yes"):
                values.append(1)
            elif text in ("0", "false", "off", "no"):
                values.append(0)
            else:
                raise ConfigError(f"{raw!r} is not a coil value (use 0/1, true/false, on/off)")
            continue
        try:
            number = int(text, 0)
        except ValueError as exc:
            raise ConfigError(f"{raw!r} is not an integer (0x prefix allowed)") from exc
        if not 0 <= number <= 0xFFFF:
            raise ConfigError(f"{raw!r} is outside 0..65535")
        values.append(number)
    return values


__all__ = ["build_parser", "main"]
