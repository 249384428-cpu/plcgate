from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.audit import AuditLog  # noqa: E402
from plcgate.config import parse_device  # noqa: E402
from plcgate.device import TagDevice  # noqa: E402
from plcgate.errors import ConfigError  # noqa: E402
from plcgate.policy.engine import PolicyEngine  # noqa: E402
from plcgate.policy.model import PolicyDocument, parse_policy  # noqa: E402

DOCUMENT = {
    "id": "rig",
    "name": "Rig",
    "units": [
        {
            "id": 1,
            "name": "Rig PLC",
            "tags": [
                {"name": "pump_run", "area": "coil", "address": 0},
                {"name": "pump_reset", "area": "coil", "address": 1},
                {"name": "valve_open", "area": "coil", "address": 2},
                {"name": "alarm", "area": "discrete", "address": 0},
                {"name": "setpoint", "area": "holding", "address": 100, "scale": 0.01},
                {"name": "mode", "area": "holding", "address": 101},
                {"name": "tank_level", "area": "input", "address": 0, "scale": 0.01},
            ],
        }
    ],
}

POLICY = {
    "mode": "enforce",
    "devices": {
        "rig": {
            "units": [1],
            "read": {"areas": ["coil", "holding", "input"], "max_count": 4, "max_tags": 3},
            "write": {
                "allow": ["pump*", "setpoint", "mode", "valve_open"],
                "deny": ["pump_reset"],
                "require_confirm": True,
                "rate_limit": {"count": 2, "per_seconds": 60},
                "limits": {
                    "setpoint": {"min": 0.5, "max": 6.0},
                    "mode": {"values": [0, 1, 2]},
                },
            },
            "interlocks": [
                {"writing": "pump_run", "require_tag": "valve_open", "op": "equals", "value": True}
            ],
        }
    },
}


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class PolicyFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.device = TagDevice.local(parse_device(DOCUMENT))
        self.audit = AuditLog(pathlib.Path(self.tmp.name) / "audit.jsonl")
        self.clock = Clock()
        self.engine = PolicyEngine(
            parse_policy(POLICY, "test"),
            audit=self.audit,
            lockout_path=pathlib.Path(self.tmp.name) / "lockout.flag",
            clock=self.clock,
        )

    def grant(self) -> None:
        self.engine.execute_write(
            self.device, "valve_open", True, confirm=True, confirm_token=self._token("valve_open", True)
        )

    def _token(self, tag: str, value) -> str:
        decision = self.engine.evaluate_write(self.device, tag, value, confirm=True)
        self.assertIsNotNone(decision.confirm, decision.message)
        return decision.confirm.token

    def write(self, tag: str, value, reason: str = ""):
        token = self._token(tag, value)
        return self.engine.execute_write(
            self.device, tag, value, confirm=True, confirm_token=token, reason=reason
        )


class WritePolicyTests(PolicyFixture):
    def test_allow_list_matches_globs(self) -> None:
        decision = self.engine.evaluate_write(self.device, "valve_open", True, confirm=True)
        self.assertEqual(decision.status, "confirmation_required")
        self.assertTrue(any(check.name == "allow_listed" and check.ok for check in decision.checks))

    def test_read_only_discrete_tag(self) -> None:
        decision = self.engine.evaluate_write(self.device, "alarm", True)
        self.assertEqual(decision.code, "tag_read_only")

    def test_deny_pattern_wins(self) -> None:
        decision = self.engine.evaluate_write(self.device, "pump_reset", True)
        self.assertEqual(decision.code, "tag_denied")

    def test_limit_minimum(self) -> None:
        decision = self.engine.evaluate_write(self.device, "setpoint", 0.1, confirm=True)
        self.assertEqual(decision.code, "value_out_of_range")

    def test_limit_enum(self) -> None:
        decision = self.engine.evaluate_write(self.device, "mode", 7, confirm=True)
        self.assertEqual(decision.code, "value_out_of_range")

    def test_interlock_blocks(self) -> None:
        outcome = self.engine.execute_write(self.device, "pump_run", True, confirm=True)
        self.assertFalse(outcome.decision.allowed)
        self.assertEqual(outcome.decision.code, "interlock_failed")
        self.assertFalse(self.device.read_tag("pump_run").value)

    def test_interlock_allows(self) -> None:
        self.grant()
        outcome = self.write("pump_run", True)
        self.assertTrue(outcome.decision.allowed, outcome.decision.message)
        self.assertTrue(self.device.read_tag("pump_run").value)

    def test_interlock_unreadable_fails_closed(self) -> None:
        document = dict(POLICY)
        document["devices"] = {
            "rig": {
                **POLICY["devices"]["rig"],
                "interlocks": [{"writing": "pump_run", "require_tag": "does_not_exist", "value": True}],
            }
        }
        engine = PolicyEngine(parse_policy(document, "test"))
        outcome = engine.execute_write(
            self.device, "pump_run", True, confirm=True, confirm_token="x"
        )
        self.assertEqual(outcome.decision.code, "interlock_unreadable")

    def test_read_only_tag(self) -> None:
        decision = self.engine.evaluate_write(self.device, "tank_level", 5.0)
        self.assertEqual(decision.code, "tag_read_only")

    def test_unknown_tag(self) -> None:
        decision = self.engine.evaluate_write(self.device, "nope", 1)
        self.assertEqual(decision.code, "unknown_tag")

    def test_unknown_unit(self) -> None:
        decision = self.engine.evaluate_write(self.device, "pump_run", True, unit_id=7)
        self.assertEqual(decision.code, "unknown_tag")


class ConfirmationTests(PolicyFixture):
    def test_confirmation_required(self) -> None:
        decision = self.engine.evaluate_write(self.device, "valve_open", True)
        self.assertEqual(decision.status, "confirmation_required")
        self.assertIsNotNone(decision.confirm)
        self.assertFalse(decision.allowed)
        self.assertEqual(self.device.read_tag("valve_open").value, False)

    def test_confirm_flag_without_token(self) -> None:
        decision = self.engine.evaluate_write(self.device, "valve_open", True, confirm=True)
        self.assertEqual(decision.status, "confirmation_required")

    def test_token_bound_to_value(self) -> None:
        token = self._token("setpoint", 4.5)
        outcome = self.engine.execute_write(
            self.device, "setpoint", 5.5, confirm=True, confirm_token=token
        )
        self.assertEqual(outcome.decision.code, "invalid_confirmation")

    def test_token_bound_to_tag(self) -> None:
        token = self._token("setpoint", 4.5)
        outcome = self.engine.execute_write(
            self.device, "mode", 1, confirm=True, confirm_token=token
        )
        self.assertEqual(outcome.decision.code, "invalid_confirmation")

    def test_garbage_token(self) -> None:
        outcome = self.engine.execute_write(
            self.device, "valve_open", True, confirm=True, confirm_token="v1.1.deadbeef"
        )
        self.assertEqual(outcome.decision.code, "invalid_confirmation")

    def test_expired_token(self) -> None:
        engine = PolicyEngine(
            parse_policy(POLICY, "test"), confirm_ttl=-1.0, lockout_path=pathlib.Path(self.tmp.name) / "lockout.flag"
        )
        decision = engine.evaluate_write(self.device, "valve_open", True)
        token = decision.confirm.token  # type: ignore[union-attr]
        outcome = engine.execute_write(self.device, "valve_open", True, confirm=True, confirm_token=token)
        self.assertEqual(outcome.decision.code, "invalid_confirmation")

    def test_execute_writes_and_audits(self) -> None:
        outcome = self.write("setpoint", 4.2, reason="operator request")
        self.assertTrue(outcome.decision.allowed)
        self.assertIsNotNone(outcome.result)
        self.assertTrue(outcome.result.verified)
        self.assertEqual(outcome.result.before, 0.0)
        self.assertEqual(outcome.result.after, 4.2)
        self.assertIsNotNone(outcome.audit)
        self.assertEqual(outcome.audit["status"], "allow")
        self.assertTrue(outcome.audit["executed"])
        report = AuditLog.verify(self.audit.path)
        self.assertTrue(report.ok, report.message)


class ReadPolicyTests(PolicyFixture):
    def test_read_allowed(self) -> None:
        decision = self.engine.evaluate_read(self.device, 1, "holding", 2, tag_count=2)
        self.assertTrue(decision.allowed)

    def test_area_not_allowed(self) -> None:
        decision = self.engine.evaluate_read(self.device, 1, "discrete", 1)
        self.assertEqual(decision.code, "area_not_allowed")

    def test_count_limit(self) -> None:
        decision = self.engine.evaluate_read(self.device, 1, "holding", 5)
        self.assertEqual(decision.code, "count_limit")

    def test_tag_limit(self) -> None:
        decision = self.engine.evaluate_read(self.device, 1, "holding", 1, tag_count=4)
        self.assertEqual(decision.code, "tag_limit")

    def test_unit_not_allowed(self) -> None:
        decision = self.engine.evaluate_read(self.device, 2, "holding", 1)
        self.assertEqual(decision.code, "unit_not_allowed")

    def test_device_without_policy(self) -> None:
        document = {"devices": {"other": {}}}
        engine = PolicyEngine(parse_policy(document, "test"))
        decision = engine.evaluate_read(self.device, 1, "holding", 1)
        self.assertEqual(decision.code, "device_not_configured")


class ModeTests(PolicyFixture):
    def test_dry_run_does_not_write(self) -> None:
        engine = PolicyEngine(
            parse_policy({**POLICY, "mode": "dry-run"}, "test"),
            lockout_path=pathlib.Path(self.tmp.name) / "lockout.flag",
        )
        outcome = engine.execute_write(self.device, "valve_open", True, confirm=True)
        self.assertEqual(outcome.decision.status, "dry_run")
        self.assertIsNone(outcome.result)
        self.assertFalse(self.device.read_tag("valve_open").value)

    def test_monitor_writes_despite_violation(self) -> None:
        engine = PolicyEngine(
            parse_policy({**POLICY, "mode": "monitor"}, "test"),
            lockout_path=pathlib.Path(self.tmp.name) / "lockout.flag",
        )
        outcome = engine.execute_write(self.device, "pump_reset", True, confirm=True)
        self.assertEqual(outcome.decision.status, "monitored")
        self.assertTrue(self.device.read_tag("pump_reset").value)

    def test_lockout(self) -> None:
        self.engine.lock("fire drill")
        decision = self.engine.evaluate_write(self.device, "valve_open", True, confirm=True)
        self.assertEqual(decision.code, "lockout_active")
        self.assertIn("fire drill", decision.message)
        self.engine.unlock()
        decision = self.engine.evaluate_write(self.device, "valve_open", True, confirm=True)
        self.assertNotEqual(decision.code, "lockout_active")

    def test_lockout_without_path(self) -> None:
        engine = PolicyEngine(parse_policy(POLICY, "test"))
        with self.assertRaises(ConfigError):
            engine.lock("nope")


class RateLimitTests(PolicyFixture):
    def test_rate_limit(self) -> None:
        self.assertEqual(self.write("valve_open", True).decision.allowed, True)
        self.assertEqual(self.write("valve_open", False).decision.allowed, True)
        third = self.write("valve_open", True)
        self.assertEqual(third.decision.code, "rate_limited")
        self.assertIn("retry in", third.decision.message)
        self.clock.advance(61)
        self.assertTrue(self.write("valve_open", True).decision.allowed)

    def test_rate_limit_is_per_tag(self) -> None:
        self.assertTrue(self.write("valve_open", True).decision.allowed)
        self.assertTrue(self.write("valve_open", False).decision.allowed)
        # a different tag has its own window
        self.assertTrue(self.write("mode", 1).decision.allowed)


class DefaultPolicyTests(unittest.TestCase):
    def test_default_is_fail_closed(self) -> None:
        device = TagDevice.local(parse_device(DOCUMENT))
        engine = PolicyEngine(PolicyDocument.default())
        decision = engine.evaluate_write(device, "valve_open", True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, "tag_not_allowlisted")
        read = engine.evaluate_read(device, 1, "holding", 1)
        self.assertTrue(read.allowed)


if __name__ == "__main__":
    unittest.main()

class PolicyParsingTests(unittest.TestCase):
    def parse(self, document):
        return parse_policy(document, "test")

    def test_invalid_mode(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"mode": "chaos", "devices": {"*": {}}})

    def test_empty_devices(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"devices": {}})

    def test_unknown_read_area(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"devices": {"*": {"read": {"areas": ["telepathy"]}}}})

    def test_units_must_be_a_list(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"devices": {"*": {"units": 1}}})

    def test_allow_must_be_strings(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"devices": {"*": {"write": {"allow": [1, 2]}}}})

    def test_rate_limit_validation(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"devices": {"*": {"write": {"rate_limit": {"count": 0, "per_seconds": 1}}}}})

    def test_limits_values_must_be_a_list(self) -> None:
        document = {"devices": {"*": {"write": {"limits": {"tag": {"values": 3}}}}}}
        with self.assertRaises(ConfigError):
            self.parse(document)

    def test_interlock_requires_writing(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse({"devices": {"*": {"interlocks": [{"require_tag": "x"}]}}})

    def test_interlock_bad_operator(self) -> None:
        with self.assertRaises(ConfigError):
            self.parse(
                {"devices": {"*": {"interlocks": [{"writing": "x", "require_tag": "y", "op": "~="}]}}}
            )

    def test_interlock_require_shorthand(self) -> None:
        document = {
            "devices": {
                "*": {"interlocks": [{"writing": "pump", "require": {"tag": "valve", "equals": True}}]}
            }
        }
        interlock = self.parse(document).device("pump-device").interlocks[0]  # type: ignore[union-attr]
        self.assertEqual(interlock.require_tag, "valve")
        self.assertTrue(interlock.holds(True))
        self.assertFalse(interlock.holds(False))

    def test_interlock_comparators(self) -> None:
        from plcgate.policy.model import Interlock

        self.assertTrue(Interlock(("t",), "x", "gt", 5).holds(6))
        self.assertFalse(Interlock(("t",), "x", "gt", 5).holds(5))
        self.assertTrue(Interlock(("t",), "x", "lte", 5).holds(5))
        self.assertTrue(Interlock(("t",), "x", "in", (1, 2)).holds(2))
        self.assertTrue(Interlock(("t",), "x", "not_in", (1, 2)).holds(3))
        self.assertTrue(Interlock(("t",), "x", "not_equals", 1).holds(2))
        self.assertFalse(Interlock(("t",), "x", "gt", 5).holds("not a number"))

    def test_write_policy_globs(self) -> None:
        policy = self.parse(
            {
                "devices": {
                    "*": {
                        "write": {
                            "allow": ["pump*", "valve"],
                            "deny": ["pump_reset"],
                            "limits": {"pump*": {"max": 3}},
                        }
                    }
                }
            }
        ).device("x").write  # type: ignore[union-attr]
        self.assertTrue(policy.allows("pump_run"))
        self.assertTrue(policy.allows("valve"))
        self.assertFalse(policy.allows("pump_reset"))
        self.assertFalse(policy.allows("heater"))
        self.assertEqual(policy.limit_for("pump_speed").maximum, 3)  # type: ignore[union-attr]

    def test_default_document(self) -> None:
        document = PolicyDocument.default()
        self.assertIsNotNone(document.device("anything"))
        self.assertFalse(document.device("anything").write.allows("x"))  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
