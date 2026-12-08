"""A dependency-free MCP server over stdio.

MCP (Model Context Protocol) stdio transport is newline delimited JSON-RPC
2.0 on stdin/stdout. Implementing it directly keeps plcgate runnable on an
air-gapped engineering laptop with nothing but CPython installed.

Implemented surface:

* ``initialize`` / ``notifications/initialized`` / ``ping``
* ``tools/list`` / ``tools/call`` (9 tools)
* ``resources/list`` / ``resources/templates/list`` / ``resources/read``

Everything the agent can do goes through :class:`PolicyEngine`, including
reads, so a denied read is as visible as a denied write.
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any, TextIO

from .. import __version__
from ..audit import AuditLog
from ..device import TagDevice
from ..errors import ConfigError, DeviceException, PlcgateError, PolicyDenied, TransportError
from ..policy.engine import Decision, PolicyEngine

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"
SERVER_NAME = "plcgate"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class McpServer:
    """Serves one JSON-RPC session on a pair of text streams."""

    def __init__(
        self,
        devices: dict[str, TagDevice],
        engine: PolicyEngine,
        audit: AuditLog | None = None,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        actor: str = "agent",
        stderr: TextIO | None = None,
    ) -> None:
        if not devices:
            raise ConfigError("the MCP bridge needs at least one device")
        self.devices = devices
        self.engine = engine
        self.audit = audit
        self.actor = actor
        self._stdin = stdin or sys.stdin
        self._stdout = stdout or sys.stdout
        self._stderr = stderr or sys.stderr
        self.protocol_version = DEFAULT_PROTOCOL
        self.client_info: dict[str, Any] = {}
        self.requests_handled = 0
        self.tool_calls = 0

    # -- transport -------------------------------------------------------------
    def serve_forever(self) -> None:
        stdin = self._stdin
        while True:
            line = stdin.readline()
            if line == "":
                break
            line = line.strip()
            if not line:
                continue
            response = self.handle_line(line)
            if response is not None:
                self._write(response)

    def handle_line(self, line: str) -> dict[str, Any] | None:
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            return _error(None, PARSE_ERROR, f"invalid JSON: {exc.msg}")
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "a message must be a JSON object")
        return self.handle_message(message)

    def _write(self, payload: dict[str, Any]) -> None:
        self._stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._stdout.flush()

    # -- dispatch --------------------------------------------------------------
    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params") or {}
        is_notification = "id" not in message
        if not isinstance(method, str):
            return None if is_notification else _error(msg_id, INVALID_REQUEST, "missing method")
        if not isinstance(params, dict):
            return None if is_notification else _error(msg_id, INVALID_PARAMS, "params must be an object")

        self.requests_handled += 1
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method.startswith("notifications/"):
                return None
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self._tool_definitions()}
            elif method == "tools/call":
                self.tool_calls += 1
                result = self._call_tool(params)
            elif method == "resources/list":
                result = {"resources": self._resources()}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": self._resource_templates()}
            elif method == "resources/read":
                result = self._read_resource(params)
            elif method == "prompts/list":
                result = {"prompts": []}
            else:
                return None if is_notification else _error(
                    msg_id, METHOD_NOT_FOUND, f"method {method!r} is not supported"
                )
        except ConfigError as exc:
            return None if is_notification else _error(msg_id, INVALID_PARAMS, str(exc))
        except Exception as exc:  # noqa: BLE001 - never kill the session
            traceback.print_exc(file=self._stderr)
            return None if is_notification else _error(msg_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        self.protocol_version = requested if requested in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL
        client_info = params.get("clientInfo")
        if isinstance(client_info, dict):
            self.client_info = client_info
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": (
                "You are connected to plcgate, a safety gate in front of real industrial "
                "Modbus devices. Start with plc_list_devices and plc_read_tags. Writes go "
                "through plc_write_tag: the tag must be allow-listed by an engineer, value "
                "limits and interlocks apply, and an operator confirmation token may be "
                "required. Audit entries are hash chained and can be checked with "
                "plc_audit_verify. If plc_write_tag returns status=confirmation_required, ask "
                "the human to approve, then retry with confirm=true and the returned "
                "confirm_token. Never invent tag names or values: read the map first. "
                "plc_emergency_stop is always available and only an operator can undo it."
            ),
        }

    # -- tools -----------------------------------------------------------------
    def _tool_definitions(self) -> list[dict[str, Any]]:
        device_names = sorted(self.devices)
        return [
            {
                "name": "plc_list_devices",
                "title": "List configured devices",
                "description": (
                    "List the devices this bridge can reach, their units, tag counts and whether "
                    "writes are possible. Call this first."
                ),
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "outputSchema": {
                    "type": "object",
                    "properties": {"devices": {"type": "array", "items": {"type": "object"}}},
                    "required": ["devices"],
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
            },
            {
                "name": "plc_device_map",
                "title": "Read a register map",
                "description": (
                    "Return the tag catalogue of a device: name, area, address, type, scale, "
                    "engineering unit and access rights. Read this before writing anything."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device": {"type": "string", "enum": device_names},
                        "unit": {"type": "integer", "minimum": 0, "maximum": 255},
                    },
                    "required": ["device"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
            },
            {
                "name": "plc_read_tags",
                "title": "Read tags",
                "description": (
                    "Read named tags (or every tag of a unit when 'tags' is omitted) and return "
                    "engineering values with raw words and quality flags."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device": {"type": "string", "enum": device_names},
                        "unit": {"type": "integer", "minimum": 0, "maximum": 255},
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 128,
                            "description": "Tag names; omit to read the whole unit.",
                        },
                    },
                    "required": ["device"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
            },
            {
                "name": "plc_read_area",
                "title": "Read raw Modbus area",
                "description": (
                    "Read raw coils, discrete inputs, holding or input registers by address. "
                    "Use this for addresses that are not in the tag map."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device": {"type": "string", "enum": device_names},
                        "unit": {"type": "integer", "minimum": 0, "maximum": 255},
                        "area": {"type": "string", "enum": ["coil", "discrete", "holding", "input"]},
                        "address": {"type": "integer", "minimum": 0, "maximum": 65535},
                        "count": {"type": "integer", "minimum": 1, "maximum": 125},
                    },
                    "required": ["device", "area", "address"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
            },
            {
                "name": "plc_write_tag",
                "title": "Write a tag",
                "description": (
                    "Write one tag. Every write is checked against the engineer's policy "
                    "(allow list, value limits, interlocks, rate limit). When the policy "
                    "requires confirmation the call returns status=confirmation_required with a "
                    "short-lived confirm_token; ask the operator, then call again with "
                    "confirm=true and that token."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device": {"type": "string", "enum": device_names},
                        "unit": {"type": "integer", "minimum": 0, "maximum": 255},
                        "tag": {"type": "string"},
                        "value": {
                            "description": "Engineering value: bool for coils, number for registers.",
                            "oneOf": [
                                {"type": "boolean"},
                                {"type": "number"},
                                {"type": "string"},
                            ],
                        },
                        "confirm": {"type": "boolean", "default": False},
                        "confirm_token": {"type": "string"},
                        "reason": {
                            "type": "string",
                            "maxLength": 500,
                            "description": "Why this write is needed; stored in the audit log.",
                        },
                    },
                    "required": ["device", "tag", "value"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
            },
            {
                "name": "plc_policy_explain",
                "title": "Explain the policy",
                "description": (
                    "Show the rules that apply to a device, and for a given tag whether it is "
                    "writable and which limits, interlocks and confirmation rules apply. Use it "
                    "to explain a refusal to a human."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device": {"type": "string", "enum": device_names},
                        "tag": {"type": "string"},
                    },
                    "required": ["device"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
            },
            {
                "name": "plc_audit_verify",
                "title": "Verify the audit log",
                "description": (
                    "Verify the SHA-256 hash chain of the audit log and return the most recent "
                    "entries. A broken chain means the log was edited after the fact."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"tail": {"type": "integer", "minimum": 0, "maximum": 50, "default": 5}},
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
            },
            {
                "name": "plc_emergency_stop",
                "title": "Trip the write lockout",
                "description": (
                    "Create the lockout flag: every write is refused until an operator clears it "
                    "from the command line. Use it when anything looks unsafe. It cannot be undone "
                    "through this interface."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string", "maxLength": 200, "default": "tripped by agent"}
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
            },
            {
                "name": "plc_status",
                "title": "Bridge status",
                "description": "Policy mode, lockout state, audit chain position and call counters.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
            },
        ]

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str):
            raise ConfigError("tools/call needs a tool name")
        if not isinstance(arguments, dict):
            raise ConfigError("tools/call arguments must be an object")
        handler = getattr(self, f"_tool_{name.removeprefix('plc_')}", None)
        if handler is None:
            raise ConfigError(f"unknown tool {name!r}")
        try:
            return handler(arguments)
        except ConfigError as exc:
            return _tool_error(str(exc), {"code": "bad_request"})
        except PolicyDenied as exc:
            return _tool_error(str(exc), {"code": "policy_denied"})
        except (DeviceException, TransportError, PlcgateError) as exc:
            return _tool_error(f"{type(exc).__name__}: {exc}", {"code": "device_error"})

    # -- tool implementations --------------------------------------------------
    def _tool_list_devices(self, args: dict[str, Any]) -> dict[str, Any]:
        devices = []
        for device in self.devices.values():
            policy = self.engine.document.device(device.id)
            writable = []
            for unit in device.config.units.values():
                writable.extend(
                    tag.name for tag in unit.tags.values() if tag.writable and _writable(policy, tag.name)
                )
            devices.append(
                {
                    "device": device.id,
                    "name": device.name,
                    "description": device.config.description,
                    "units": [
                        {
                            "id": unit.id,
                            "name": unit.name,
                            "tags": len(unit.tags),
                            "sizes": unit.sizes,
                        }
                        for unit in device.config.units.values()
                    ],
                    "tags": device.config.tag_count,
                    "writable_tags": sorted(writable),
                    "mode": self.engine.document.mode,
                }
            )
        payload = {"devices": devices}
        lines = [
            f"{item['device']}: {item['tags']} tags, {len(item['writable_tags'])} writable"
            for item in devices
        ]
        return _tool_ok("\n".join(lines) or "no devices", payload)

    def _tool_device_map(self, args: dict[str, Any]) -> dict[str, Any]:
        device = self._device(args)
        payload = device.map_document(args.get("unit"))
        lines = [f"{device.id}: {device.name}"]
        for unit in payload["units"]:
            lines.append(f"  unit {unit['id']} ({unit['name']})")
            for tag in unit["tags"]:
                access = "rw" if tag["writable"] else "ro"
                scaling = f" x{tag['scale']}" if tag["scale"] != 1 else ""
                lines.append(
                    f"    {tag['name']:<24} {tag['area']}[{tag['address']}] {tag['type']}"
                    f"{scaling} {tag['unit']} ({access})"
                )
        return _tool_ok("\n".join(lines), payload)

    def _tool_read_tags(self, args: dict[str, Any]) -> dict[str, Any]:
        device = self._device(args)
        tags = args.get("tags")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ConfigError("'tags' must be a list of tag names")
        unit = _opt_int(args.get("unit"), "unit")
        if tags:
            checked: set[tuple[int, str]] = set()
            for name in tags:
                resolved_unit, resolved_tag = device.config.find(name, unit)
                if (resolved_unit.id, resolved_tag.area) in checked:
                    continue
                checked.add((resolved_unit.id, resolved_tag.area))
                decision = self.engine.evaluate_read(
                    device,
                    unit_id=resolved_unit.id,
                    area=resolved_tag.area,
                    count=resolved_tag.words,
                    tag_count=len(tags),
                )
                if not decision.allowed:
                    return _tool_denied(decision)
        readings, errors = device.read_many(tags, unit_id=unit)
        payload = {
            "device": device.id,
            "readings": [reading.to_dict() for reading in readings],
            "errors": [{key: value for key, value in error.items() if key != "exception"} for error in errors],
        }
        lines = [
            f"{item['tag']} = {item['value']}"
            + (f" {item['unit']}" if item.get("unit") else "")
            + f"  [{item['area']}[{item['address']}], raw {item['raw']}, {item['quality']}]"
            for item in payload["readings"]
        ]
        if errors:
            lines.append(f"{len(errors)} tag(s) could not be read")
        return _tool_ok("\n".join(lines) or "no tags", payload, is_error=bool(errors) and not readings)

    def _tool_read_area(self, args: dict[str, Any]) -> dict[str, Any]:
        device = self._device(args)
        area = str(args.get("area", "")).lower()
        if area not in ("coil", "discrete", "holding", "input"):
            raise ConfigError("'area' must be coil, discrete, holding or input")
        address = _require_int(args, "address")
        count = _opt_int(args.get("count"), "count") or 1
        unit = _opt_int(args.get("unit"), "unit")
        decision = self.engine.evaluate_read(device, unit_id=unit, area=area, count=count)
        if not decision.allowed:
            return _tool_denied(decision)
        values = device.read_area(area, address, count, unit_id=unit)
        payload = {
            "device": device.id,
            "area": area,
            "address": address,
            "count": count,
            "values": values,
        }
        preview = ", ".join(str(value) for value in values[:32])
        if len(values) > 32:
            preview += ", ..."
        return _tool_ok(f"{area}[{address}..{address + count - 1}] = {preview}", payload)

    def _tool_write_tag(self, args: dict[str, Any]) -> dict[str, Any]:
        device = self._device(args)
        tag = args.get("tag")
        if not isinstance(tag, str):
            raise ConfigError("'tag' must be a string")
        if "value" not in args:
            raise ConfigError("'value' is required")
        unit = _opt_int(args.get("unit"), "unit")
        confirm = bool(args.get("confirm", False))
        outcome = self.engine.execute_write(
            device,
            tag,
            args["value"],
            unit_id=unit,
            confirm_token=args.get("confirm_token"),
            confirm=confirm,
            actor=self.actor,
            reason=str(args.get("reason", "")),
        )
        decision = outcome.decision
        payload: dict[str, Any] = {"decision": decision.to_dict()}
        if outcome.result is not None:
            payload["result"] = outcome.result.to_dict()
        else:
            resolved = decision.preview or {}
            payload["result"] = None
            if resolved:
                payload["target"] = resolved
        if outcome.audit is not None:
            payload["audit"] = {
                "seq": outcome.audit.get("seq"),
                "hash": outcome.audit.get("hash"),
                "path": str(self.audit.path) if self.audit else None,
            }
        if decision.status == "confirmation_required":
            token = decision.confirm.token if decision.confirm else ""
            text = (
                f"{decision.message}\n"
                f"Ask the operator to approve writing {tag}={args['value']!r}, then call "
                f"plc_write_tag again with confirm=true and confirm_token={token!r}."
            )
            return _tool_ok(text, payload, is_error=False)
        if not decision.allowed:
            return _tool_denied(decision, extra=payload)
        result = outcome.result
        assert result is not None
        text = (
            f"{tag} = {result.after} (was {result.before}) "
            f"[{result.area}[{result.address}] raw {list(result.words)}] "
            f"{'verified' if result.verified else 'NOT verified'}"
        )
        return _tool_ok(text, payload)

    def _tool_policy_explain(self, args: dict[str, Any]) -> dict[str, Any]:
        device = self._device(args)
        policy = self.engine.document.device(device.id)
        if policy is None:
            return _tool_ok(f"{device.id} has no policy: all writes are refused", {"device": device.id})
        payload: dict[str, Any] = {
            "device": device.id,
            "mode": self.engine.document.mode,
            "units": sorted(policy.units) if policy.units else "all",
            "read": {
                "areas": sorted(policy.read.areas),
                "max_count": policy.read.max_count,
                "max_tags": policy.read.max_tags,
            },
            "write": {
                "allow": list(policy.write.allow),
                "deny": list(policy.write.deny),
                "require_confirm": policy.write.require_confirm,
                "rate_limit": (
                    {
                        "count": policy.write.rate_limit.count,
                        "per_seconds": policy.write.rate_limit.per_seconds,
                    }
                    if policy.write.rate_limit
                    else None
                ),
                "limits": {
                    pattern: {
                        "min": spec.minimum,
                        "max": spec.maximum,
                        "values": list(spec.allowed) if spec.allowed is not None else None,
                    }
                    for pattern, spec in policy.write.limits.items()
                },
            },
            "interlocks": [
                {
                    "writing": list(interlock.writing),
                    "require_tag": interlock.require_tag,
                    "op": interlock.op,
                    "value": interlock.value,
                    "message": interlock.message,
                }
                for interlock in policy.interlocks
            ],
            "lockout": self.engine.lockout_reason(),
        }
        lines = [f"device {device.id}: mode {payload['mode']}"]
        if args.get("tag"):
            tag_name = str(args["tag"])
            try:
                unit, tag = device.config.find(tag_name)
            except ConfigError as exc:
                return _tool_error(str(exc), {"code": "unknown_tag"})
            writable = tag.writable and _writable(policy, tag.name)
            payload["tag"] = {
                "name": tag.name,
                "unit": unit.id,
                "area": tag.area,
                "address": tag.address,
                "type": tag.type,
                "writable": writable,
                "why": _why(policy, tag.name) if not writable else "allow list matches",
            }
            lines.append(
                f"{tag.name}: {'writable' if writable else 'NOT writable'} ({payload['tag']['why']})"
            )
        else:
            tags = []
            for unit in device.config.units.values():
                for tag in unit.tags.values():
                    tags.append(
                        {
                            "name": tag.name,
                            "unit": unit.id,
                            "area": tag.area,
                            "writable": tag.writable and _writable(policy, tag.name),
                        }
                    )
            payload["tags"] = sorted(tags, key=lambda item: item["name"])
            lines.append(
                f"{sum(1 for item in payload['tags'] if item['writable'])} of {len(tags)} tags writable"
            )
        return _tool_ok("\n".join(lines), payload)

    def _tool_audit_verify(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.audit is None:
            return _tool_ok("no audit log configured", {"enabled": False, "ok": True, "entries": 0})
        tail = _opt_int(args.get("tail"), "tail")
        report = AuditLog.verify(self.audit.path)
        payload = {
            "enabled": True,
            "path": str(self.audit.path),
            "verification": report.to_dict(),
            "tail": self.audit.tail(tail if tail is not None else 5),
        }
        text = f"{report.message} ({report.entries} entries)"
        if not report.ok:
            text = f"AUDIT CHAIN BROKEN at entry {report.broken_at}: {report.message}"
        return _tool_ok(text, payload, is_error=not report.ok)

    def _tool_emergency_stop(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.engine.lockout_path is None:
            return _tool_error(
                "this deployment has no lockout_file configured; set one in the policy",
                {"code": "no_lockout"},
            )
        reason = str(args.get("reason") or "tripped by agent")
        path = self.engine.lock(reason)
        entry = self.audit.append(
            {"event": "lockout", "actor": self.actor, "device": "*", "reason": reason, "status": "allow"}
        ) if self.audit else None
        payload = {
            "lockout": {"path": str(path), "reason": reason, "active": True},
            "audit": {"seq": entry.get("seq")} if entry else None,
        }
        return _tool_ok(
            f"write lockout active at {path} (reason: {reason}). Only an operator can clear it.",
            payload,
        )

    def _tool_status(self, args: dict[str, Any]) -> dict[str, Any]:
        report = AuditLog.verify(self.audit.path) if self.audit else None
        payload = {
            "server": {"name": SERVER_NAME, "version": __version__, "protocol": self.protocol_version},
            "actor": self.actor,
            "mode": self.engine.document.mode,
            "policy_source": self.engine.document.source,
            "lockout": self.engine.lockout_reason(),
            "devices": sorted(self.devices),
            "audit": (
                {
                    "path": str(self.audit.path),
                    "entries": report.entries,
                    "ok": report.ok,
                }
                if report
                else None
            ),
            "counters": {
                "requests": self.requests_handled,
                "tool_calls": self.tool_calls,
                "writes_allowed": self.engine.allowed,
                "writes_denied": self.engine.denied,
            },
        }
        lines = [
            f"plcgate {__version__} mode={payload['mode']} devices={len(self.devices)}",
            f"lockout: {payload['lockout'] or 'clear'}",
            f"audit: {report.entries if report else 0} entries, chain {'ok' if report and report.ok else 'unverified'}",
        ]
        return _tool_ok("\n".join(lines), payload)

    # -- resources -------------------------------------------------------------
    def _resources(self) -> list[dict[str, Any]]:
        resources = [
            {
                "uri": "plcgate://devices",
                "name": "Configured devices",
                "description": "JSON list of devices, units and tag counts.",
                "mimeType": "application/json",
            }
        ]
        for device in self.devices.values():
            resources.append(
                {
                    "uri": f"plcgate://devices/{device.id}/map",
                    "name": f"{device.name} register map",
                    "description": f"Tag catalogue for {device.id}.",
                    "mimeType": "application/json",
                }
            )
            resources.append(
                {
                    "uri": f"plcgate://policy/{device.id}",
                    "name": f"{device.name} policy",
                    "description": f"Write rules and interlocks for {device.id}.",
                    "mimeType": "application/json",
                }
            )
        if self.audit is not None:
            resources.append(
                {
                    "uri": "plcgate://audit/tail",
                    "name": "Audit log tail",
                    "description": "The 20 most recent audit entries (JSON Lines).",
                    "mimeType": "application/x-ndjson",
                }
            )
        return resources

    def _resource_templates(self) -> list[dict[str, Any]]:
        return [
            {
                "uriTemplate": "plcgate://devices/{device}/map",
                "name": "device-map",
                "description": "Register map of one device.",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "plcgate://policy/{device}",
                "name": "device-policy",
                "description": "Policy of one device.",
                "mimeType": "application/json",
            },
        ]

    def _read_resource(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise ConfigError("resources/read needs a uri")
        if uri == "plcgate://devices":
            payload = {
                device_id: {
                    "name": device.name,
                    "units": sorted(device.config.units),
                    "tags": device.config.tag_count,
                }
                for device_id, device in self.devices.items()
            }
            return _contents(uri, payload, "application/json")
        if uri == "plcgate://audit/tail":
            if self.audit is None:
                raise ConfigError("no audit log configured")
            lines = [
                json.dumps(entry, ensure_ascii=False, sort_keys=True) for entry in self.audit.tail(20)
            ]
            return {
                "contents": [
                    {"uri": uri, "mimeType": "application/x-ndjson", "text": "\n".join(lines)}
                ]
            }
        if uri.startswith("plcgate://devices/") and uri.endswith("/map"):
            device_id = uri[len("plcgate://devices/") : -len("/map")]
            device = self._device({"device": device_id})
            return _contents(uri, device.map_document(), "application/json")
        if uri.startswith("plcgate://policy/"):
            device_id = uri[len("plcgate://policy/") :]
            device = self._device({"device": device_id})
            policy = self.engine.document.device(device.id)
            payload = {
                "device": device.id,
                "mode": self.engine.document.mode,
                "units": sorted(policy.units) if policy and policy.units else "all",
                "allow": list(policy.write.allow) if policy else [],
                "deny": list(policy.write.deny) if policy else [],
                "require_confirm": policy.write.require_confirm if policy else True,
                "interlocks": [
                    {"writing": list(item.writing), "require_tag": item.require_tag, "op": item.op}
                    for item in (policy.interlocks if policy else ())
                ],
            }
            return _contents(uri, payload, "application/json")
        raise ConfigError(f"unknown resource uri {uri!r}")

    # -- helpers ---------------------------------------------------------------
    def _device(self, args: dict[str, Any]) -> TagDevice:
        name = args.get("device")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"'device' is required; configured: {', '.join(sorted(self.devices))}")
        device = self.devices.get(name)
        if device is None:
            raise ConfigError(
                f"device {name!r} is not configured; available: {', '.join(sorted(self.devices))}"
            )
        return device


# -- helpers -------------------------------------------------------------------
def _writable(policy, tag_name: str) -> bool:
    if policy is None:
        return False
    return policy.write.allows(tag_name)


def _why(policy, tag_name: str) -> str:
    if policy is None:
        return "no policy for this device"
    denied = next((pattern for pattern in policy.write.deny if _glob(tag_name, pattern)), None)
    if denied:
        return f"matches deny pattern {denied!r}"
    if not policy.write.allow:
        return "the write allow list is empty"
    return "not in the write allow list"


def _glob(name: str, pattern: str) -> bool:
    import fnmatch

    return fnmatch.fnmatchcase(name, pattern)


def _tool_ok(text: str, structured: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
        "isError": is_error,
    }


def _tool_error(text: str, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {"error": text}
    payload.update(structured or {})
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": True,
    }


def _tool_denied(decision: Decision, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(extra or {})
    payload["decision"] = decision.to_dict()
    text = f"REFUSED ({decision.code}): {decision.message}"
    failed = [check for check in decision.checks if not check.ok]
    if failed:
        text += "\n" + "\n".join(f"  - {check.name}: {check.detail}" for check in failed)
    return {"content": [{"type": "text", "text": text}], "structuredContent": payload, "isError": True}


def _contents(uri: str, payload: Any, mime: str) -> dict[str, Any]:
    return {
        "contents": [
            {"uri": uri, "mimeType": mime, "text": json.dumps(payload, ensure_ascii=False, indent=2)}
        ]
    }


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _require_int(args: dict[str, Any], key: str) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key!r} must be an integer")
    return value


def _opt_int(value: Any, key: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key!r} must be an integer")
    return value


__all__ = ["McpServer", "PROTOCOL_VERSIONS"]
