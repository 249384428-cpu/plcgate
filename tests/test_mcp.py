from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.audit import AuditLog  # noqa: E402
from plcgate.config import parse_device  # noqa: E402
from plcgate.device import TagDevice  # noqa: E402
from plcgate.mcp.server import McpServer  # noqa: E402
from plcgate.policy.engine import PolicyEngine  # noqa: E402
from plcgate.policy.model import parse_policy  # noqa: E402

DOCUMENT = {
    "id": "rig",
    "name": "Rig",
    "units": [
        {
            "id": 1,
            "name": "Rig PLC",
            "tags": [
                {"name": "pump_run", "area": "coil", "address": 0},
                {"name": "valve_open", "area": "coil", "address": 1},
                {"name": "alarm", "area": "coil", "address": 2, "writable": False},
                {"name": "setpoint", "area": "holding", "address": 100, "scale": 0.01, "unit": "m"},
                {"name": "tank_level", "area": "input", "address": 0, "scale": 0.01, "unit": "m"},
            ],
        }
    ],
}

POLICY = {
    "devices": {
        "rig": {
            "units": [1],
            "read": {"areas": ["coil", "holding", "input"], "max_count": 16, "max_tags": 8},
            "write": {
                "allow": ["pump_run", "valve_open", "setpoint"],
                "deny": ["pump_reset"],
                "require_confirm": True,
                "limits": {"setpoint": {"min": 0.5, "max": 6.0}},
            },
            "interlocks": [
                {"writing": "pump_run", "require_tag": "valve_open", "value": True}
            ],
        }
    }
}


class McpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.device = TagDevice.local(parse_device(DOCUMENT))
        self.device.stores[1].set_register("input", 0, 420)
        self.audit = AuditLog(pathlib.Path(self.tmp.name) / "audit.jsonl")
        self.engine = PolicyEngine(
            parse_policy(POLICY, "test"),
            audit=self.audit,
            lockout_path=pathlib.Path(self.tmp.name) / "lockout.flag",
        )
        self.server = McpServer(
            {"rig": self.device},
            self.engine,
            audit=self.audit,
            stdin=io.StringIO(""),
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    def call(self, method: str, params: dict | None = None, msg_id: int = 1) -> dict:
        response = self.server.handle_message(
            {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
        )
        assert response is not None
        return response

    def tool(self, name: str, arguments: dict | None = None) -> dict:
        return self.call("tools/call", {"name": name, "arguments": arguments or {}})["result"]


class HandshakeTests(McpTestCase):
    def test_initialize(self) -> None:
        result = self.call("initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "plcgate")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("plc_write_tag", result["instructions"])

    def test_initialize_unknown_version_falls_back(self) -> None:
        result = self.call("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertIn(result["protocolVersion"], ("2025-06-18", "2025-03-26", "2024-11-05"))

    def test_notifications_are_silent(self) -> None:
        response = self.server.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        )
        self.assertIsNone(response)

    def test_ping(self) -> None:
        self.assertEqual(self.call("ping")["result"], {})

    def test_unknown_method(self) -> None:
        error = self.call("tools/nope")["error"]
        self.assertEqual(error["code"], -32601)

    def test_malformed_json(self) -> None:
        response = self.server.handle_line("{not json")
        self.assertEqual(response["error"]["code"], -32700)

    def test_non_object_message(self) -> None:
        response = self.server.handle_line("[1, 2, 3]")
        self.assertEqual(response["error"]["code"], -32600)

    def test_stdio_framing(self) -> None:
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        stdin = io.StringIO("\n".join(json.dumps(message) for message in messages) + "\n\n")
        stdout = io.StringIO()
        server = McpServer(
            {"rig": self.device}, self.engine, audit=self.audit, stdin=stdin, stdout=stdout
        )
        server.serve_forever()
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        payloads = [json.loads(line) for line in lines]
        self.assertEqual([payload["id"] for payload in payloads], [1, 2])


class ToolTests(McpTestCase):
    def test_tools_list(self) -> None:
        tools = self.call("tools/list")["result"]["tools"]
        self.assertEqual(len(tools), 9)
        names = {tool["name"] for tool in tools}
        self.assertEqual(
            names,
            {
                "plc_list_devices",
                "plc_device_map",
                "plc_read_tags",
                "plc_read_area",
                "plc_write_tag",
                "plc_policy_explain",
                "plc_audit_verify",
                "plc_emergency_stop",
                "plc_status",
            },
        )
        for tool in tools:
            self.assertIn("inputSchema", tool)
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_list_devices(self) -> None:
        result = self.tool("plc_list_devices")
        self.assertFalse(result["isError"])
        devices = result["structuredContent"]["devices"]
        self.assertEqual(devices[0]["device"], "rig")
        self.assertIn("pump_run", devices[0]["writable_tags"])

    def test_device_map(self) -> None:
        result = self.tool("plc_device_map", {"device": "rig"})
        payload = result["structuredContent"]
        self.assertEqual(payload["device"], "rig")
        names = [tag["name"] for tag in payload["units"][0]["tags"]]
        self.assertIn("setpoint", names)

    def test_read_tags(self) -> None:
        result = self.tool("plc_read_tags", {"device": "rig", "tags": ["tank_level", "setpoint"]})
        readings = result["structuredContent"]["readings"]
        self.assertEqual(readings[0]["tag"], "tank_level")
        self.assertEqual(readings[0]["value"], 4.2)
        self.assertEqual(readings[0]["unit"], "m")
        self.assertEqual(result["content"][0]["type"], "text")

    def test_read_all_tags(self) -> None:
        result = self.tool("plc_read_tags", {"device": "rig"})
        self.assertEqual(len(result["structuredContent"]["readings"]), 5)

    def test_read_area(self) -> None:
        result = self.tool(
            "plc_read_area", {"device": "rig", "area": "input", "address": 0, "count": 3}
        )
        self.assertEqual(result["structuredContent"]["values"], [420, 0, 0])

    def test_read_area_policy_limit(self) -> None:
        result = self.tool(
            "plc_read_area", {"device": "rig", "area": "input", "address": 0, "count": 20}
        )
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["decision"]["code"], "count_limit")

    def test_read_unknown_tag(self) -> None:
        result = self.tool("plc_read_tags", {"device": "rig", "tags": ["nope"]})
        self.assertTrue(result["isError"])

    def test_unknown_device(self) -> None:
        result = self.tool("plc_read_tags", {"device": "ghost"})
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["code"], "bad_request")

    def test_write_confirmation_flow(self) -> None:
        first = self.tool("plc_write_tag", {"device": "rig", "tag": "valve_open", "value": True})
        decision = first["structuredContent"]["decision"]
        self.assertEqual(decision["status"], "confirmation_required")
        self.assertFalse(first["isError"])
        token = decision["confirm"]["token"]

        second = self.tool(
            "plc_write_tag",
            {"device": "rig", "tag": "valve_open", "value": True, "confirm": True, "confirm_token": token},
        )
        self.assertFalse(second["isError"])
        self.assertTrue(second["structuredContent"]["result"]["verified"])
        self.assertTrue(self.device.read_tag("valve_open").value)
        self.assertIsNotNone(second["structuredContent"]["audit"]["seq"])

    def test_write_interlock_denial(self) -> None:
        result = self.tool("plc_write_tag", {"device": "rig", "tag": "pump_run", "value": True})
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["decision"]["code"], "interlock_failed")
        self.assertIn("REFUSED", result["content"][0]["text"])

    def test_write_limit_denial(self) -> None:
        result = self.tool(
            "plc_write_tag", {"device": "rig", "tag": "setpoint", "value": 9.0}
        )
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["decision"]["code"], "value_out_of_range")

    def test_write_read_only(self) -> None:
        result = self.tool("plc_write_tag", {"device": "rig", "tag": "alarm", "value": True})
        self.assertEqual(result["structuredContent"]["decision"]["code"], "tag_read_only")

    def test_policy_explain(self) -> None:
        result = self.tool("plc_policy_explain", {"device": "rig", "tag": "pump_run"})
        payload = result["structuredContent"]
        self.assertTrue(payload["tag"]["writable"])
        self.assertEqual(payload["write"]["require_confirm"], True)
        self.assertEqual(len(payload["interlocks"]), 1)
        self.assertIn("mode", payload)

    def test_audit_verify(self) -> None:
        self.tool("plc_write_tag", {"device": "rig", "tag": "valve_open", "value": True})
        result = self.tool("plc_audit_verify", {"tail": 2})
        payload = result["structuredContent"]
        self.assertTrue(payload["verification"]["ok"])
        self.assertGreaterEqual(payload["verification"]["entries"], 1)
        self.assertEqual(len(payload["tail"]), 1)

    def test_emergency_stop(self) -> None:
        result = self.tool("plc_emergency_stop", {"reason": "smoke detected"})
        self.assertFalse(result["isError"])
        self.assertTrue((pathlib.Path(self.tmp.name) / "lockout.flag").exists())
        denied = self.tool("plc_write_tag", {"device": "rig", "tag": "valve_open", "value": True})
        self.assertEqual(denied["structuredContent"]["decision"]["code"], "lockout_active")

    def test_status(self) -> None:
        result = self.tool("plc_status")
        payload = result["structuredContent"]
        self.assertEqual(payload["server"]["name"], "plcgate")
        self.assertEqual(payload["mode"], "enforce")
        self.assertIsNone(payload["lockout"])

    def test_unknown_tool(self) -> None:
        response = self.call("tools/call", {"name": "plc_explode", "arguments": {}})
        self.assertEqual(response["error"]["code"], -32602)


class ResourceTests(McpTestCase):
    def test_resources_list(self) -> None:
        resources = self.call("resources/list")["result"]["resources"]
        uris = {resource["uri"] for resource in resources}
        self.assertIn("plcgate://devices", uris)
        self.assertIn("plcgate://devices/rig/map", uris)
        self.assertIn("plcgate://policy/rig", uris)
        self.assertIn("plcgate://audit/tail", uris)

    def test_templates(self) -> None:
        templates = self.call("resources/templates/list")["result"]["resourceTemplates"]
        self.assertEqual(len(templates), 2)

    def test_read_devices_resource(self) -> None:
        contents = self.call("resources/read", {"uri": "plcgate://devices"})["result"]["contents"]
        self.assertEqual(len(contents), 1)
        payload = json.loads(contents[0]["text"])
        self.assertIn("rig", payload)

    def test_read_map_resource(self) -> None:
        contents = self.call("resources/read", {"uri": "plcgate://devices/rig/map"})["result"]["contents"]
        payload = json.loads(contents[0]["text"])
        self.assertEqual(payload["device"], "rig")

    def test_read_policy_resource(self) -> None:
        contents = self.call("resources/read", {"uri": "plcgate://policy/rig"})["result"]["contents"]
        payload = json.loads(contents[0]["text"])
        self.assertTrue(payload["require_confirm"])

    def test_read_audit_resource(self) -> None:
        self.tool("plc_write_tag", {"device": "rig", "tag": "valve_open", "value": True})
        contents = self.call("resources/read", {"uri": "plcgate://audit/tail"})["result"]["contents"]
        lines = [line for line in contents[0]["text"].splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 1)

    def test_unknown_resource(self) -> None:
        response = self.call("resources/read", {"uri": "plcgate://nothing"})
        self.assertEqual(response["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
