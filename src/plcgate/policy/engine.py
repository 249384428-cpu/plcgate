"""The policy engine: every agent decision passes through here.

Order of evaluation matters and is part of the contract:

1. device is configured, unit is allowed, tag exists
2. emergency lockout is not active
3. tag is writable, not denied, and explicitly allow-listed
4. the value is representable and inside the configured limits
5. interlocks hold (read back from the device, fail closed)
6. mode says what to do (enforce / dry-run / monitor)
7. a human confirmation token is present and valid
8. the rate limit has room

A denial always carries a machine readable ``code``, a human sentence and the
full list of checks that were run, so an agent can explain itself and an
engineer can see exactly which rule fired.
"""

from __future__ import annotations

import hmac
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..audit import AuditLog
from ..device import TagDevice, TagWriteResult
from ..errors import ConfigError
from ..model import Tag
from .model import DevicePolicy, LimitSpec, PolicyDocument, RateLimit, WritePolicy


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = {"check": self.name, "ok": self.ok}
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True)
class ConfirmTicket:
    token: str
    expires_at: float
    instructions: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "expires_at": self.expires_at,
            "instructions": self.instructions,
        }


@dataclass(frozen=True)
class Decision:
    action: str
    allowed: bool
    status: str
    code: str
    message: str
    checks: tuple[Check, ...] = ()
    confirm: ConfirmTicket | None = None
    preview: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": self.action,
            "allowed": self.allowed,
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "checks": [check.to_dict() for check in self.checks],
        }
        if self.confirm is not None:
            payload["confirm"] = self.confirm.to_dict()
        if self.preview is not None:
            payload["preview"] = self.preview
        return payload


@dataclass
class WriteOutcome:
    decision: Decision
    result: TagWriteResult | None = None
    audit: dict[str, Any] | None = None


class RateLimiter:
    """Sliding window limiter, one window per key."""

    def __init__(self, rule: RateLimit, clock: Callable[[], float] = time.monotonic) -> None:
        self.rule = rule
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, float]:
        now = self.clock()
        with self._lock:
            window = self._hits.setdefault(key, deque())
            cutoff = now - self.rule.per_seconds
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= self.rule.count:
                wait = max(0.0, self.rule.per_seconds - (now - window[0]))
                return False, round(wait, 3)
            return True, 0.0

    def commit(self, key: str) -> None:
        with self._lock:
            self._hits.setdefault(key, deque()).append(self.clock())

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class PolicyEngine:
    def __init__(
        self,
        document: PolicyDocument | None = None,
        audit: AuditLog | None = None,
        lockout_path: str | Path | None = None,
        secret: bytes | None = None,
        confirm_ttl: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.document = document or PolicyDocument.default()
        self.audit = audit
        self.confirm_ttl = confirm_ttl
        self._clock = clock
        self._secret = secret or os.urandom(32)
        path = lockout_path if lockout_path is not None else self.document.lockout_path
        self.lockout_path = Path(path) if path else None
        self._limiters: dict[tuple[str, int, float], RateLimiter] = {}
        self._write_lock = threading.Lock()
        self.denied = 0
        self.allowed = 0

    # -- emergency stop --------------------------------------------------------
    def lockout_reason(self) -> str | None:
        if self.lockout_path is None or not self.lockout_path.exists():
            return None
        try:
            reason = self.lockout_path.read_text(encoding="utf-8").strip()
        except OSError:
            reason = ""
        return reason or "lockout flag present"

    def lock(self, reason: str = "manual lockout by operator") -> Path:
        if self.lockout_path is None:
            raise ConfigError("this policy has no lockout_file configured")
        self.lockout_path.parent.mkdir(parents=True, exist_ok=True)
        self.lockout_path.write_text(reason + "\n", encoding="utf-8")
        return self.lockout_path

    def unlock(self) -> None:
        if self.lockout_path is not None and self.lockout_path.exists():
            self.lockout_path.unlink()

    # -- read decisions --------------------------------------------------------
    def evaluate_read(
        self,
        device: TagDevice,
        unit_id: int | None = None,
        area: str = "holding",
        count: int = 1,
        tag_count: int = 1,
        for_explain: bool = False,
    ) -> Decision:
        checks: list[Check] = []
        dev_policy = self.document.device(device.id)
        checks.append(Check("device_configured", dev_policy is not None, device.id))
        if dev_policy is None:
            return self._deny("read", "device_not_configured", f"device {device.id!r} has no policy", checks)

        uid = unit_id if unit_id is not None else device.config.default_unit.id
        checks.append(Check("unit_allowed", dev_policy.unit_allowed(uid), f"unit {uid}"))
        if not dev_policy.unit_allowed(uid):
            return self._deny("read", "unit_not_allowed", f"unit {uid} is not allowed by policy", checks)

        checks.append(Check("area_allowed", area in dev_policy.read.areas, area))
        if area not in dev_policy.read.areas:
            return self._deny("read", "area_not_allowed", f"area {area!r} is not readable", checks)

        checks.append(
            Check("count_limit", 1 <= count <= dev_policy.read.max_count, f"{count} <= {dev_policy.read.max_count}")
        )
        if not 1 <= count <= dev_policy.read.max_count:
            return self._deny(
                "read",
                "count_limit",
                f"{count} words exceeds the {dev_policy.read.max_count} word read limit",
                checks,
            )

        checks.append(
            Check("tag_limit", 1 <= tag_count <= dev_policy.read.max_tags, f"{tag_count} tags")
        )
        if not 1 <= tag_count <= dev_policy.read.max_tags:
            return self._deny(
                "read",
                "tag_limit",
                f"{tag_count} tags exceeds the {dev_policy.read.max_tags} tag limit",
                checks,
            )

        if self.document.audit_reads and self.audit is not None and not for_explain:
            self.audit.append(
                {
                    "event": "read",
                    "actor": "agent",
                    "device": device.id,
                    "unit_id": uid,
                    "area": area,
                    "address": None,
                    "count": count,
                    "tags": tag_count,
                    "status": "allow",
                }
            )
        return Decision("read", True, "allow", "ok", f"read of {count} {area} word(s) allowed", tuple(checks))

    # -- write decisions -------------------------------------------------------
    def evaluate_write(
        self,
        device: TagDevice,
        tag_name: str,
        value: Any,
        unit_id: int | None = None,
        confirm_token: str | None = None,
        confirm: bool = False,
        actor: str = "agent",
    ) -> Decision:
        decision = self._evaluate_write(
            device, tag_name, value, unit_id=unit_id, confirm_token=confirm_token, confirm=confirm, actor=actor
        )
        if self.document.mode != "monitor":
            return decision
        if decision.allowed and decision.status in ("allow", "dry_run"):
            extra = Check("mode", True, "monitor mode: the write is executed and audited")
            return replace(
                decision,
                status="monitored",
                code="monitor_mode",
                message="monitor mode: the write is executed and audited",
                checks=(*decision.checks, extra),
            )
        if not decision.allowed and decision.code != "lockout_active":
            extra = Check("mode", True, f"monitor mode: would deny with {decision.code}")
            return Decision(
                "write",
                True,
                "monitored",
                "monitor_mode",
                f"monitor mode: policy would deny this write ({decision.code}: {decision.message})",
                (*decision.checks, extra),
                preview=decision.preview,
            )
        return decision

    def _evaluate_write(
        self,
        device: TagDevice,
        tag_name: str,
        value: Any,
        unit_id: int | None = None,
        confirm_token: str | None = None,
        confirm: bool = False,
        actor: str = "agent",
    ) -> Decision:
        checks: list[Check] = []
        dev_policy = self.document.device(device.id)
        checks.append(Check("device_configured", dev_policy is not None, device.id))
        if dev_policy is None:
            return self._deny("write", "device_not_configured", f"device {device.id!r} has no policy", checks)

        try:
            unit, tag = device.config.find(tag_name, unit_id)
        except ConfigError as exc:
            return self._deny("write", "unknown_tag", str(exc), checks)
        where = {
            "device": device.id,
            "unit_id": unit.id,
            "tag": tag.name,
            "area": tag.area,
            "address": tag.address,
        }

        checks.append(Check("unit_allowed", dev_policy.unit_allowed(unit.id), f"unit {unit.id}"))
        if not dev_policy.unit_allowed(unit.id):
            return self._deny("write", "unit_not_allowed", f"unit {unit.id} is not allowed by policy", checks, where)

        reason = self.lockout_reason()
        checks.append(Check("lockout", reason is None, reason or "clear"))
        if reason is not None:
            return self._deny(
                "write", "lockout_active", f"writes are locked out: {reason}", checks, where
            )

        checks.append(Check("tag_writable", tag.writable, f"{tag.area}[{tag.address}]"))
        if not tag.writable:
            return self._deny(
                "write", "tag_read_only", f"tag {tag.name!r} lives in the read-only {tag.area} area", checks, where
            )

        write: WritePolicy = dev_policy.write
        denied_by = next((pattern for pattern in write.deny if _match(tag.name, pattern)), None)
        checks.append(Check("not_denied", denied_by is None, denied_by or "no deny pattern matched"))
        if denied_by is not None:
            return self._deny(
                "write", "tag_denied", f"tag {tag.name!r} matches the deny pattern {denied_by!r}", checks, where
            )

        checks.append(Check("allow_listed", write.allows(tag.name), ", ".join(write.allow) or "no allow list"))
        if not write.allows(tag.name):
            return self._deny(
                "write",
                "tag_not_allowlisted",
                f"tag {tag.name!r} is not in the write allow list",
                checks,
                where,
            )

        try:
            words = tag.encode(value)
        except ConfigError as exc:
            checks.append(Check("value_encodable", False, str(exc)))
            return self._deny("write", "invalid_value", str(exc), checks, where)
        checks.append(Check("value_encodable", True, f"raw {words}"))

        limit = write.limit_for(tag.name)
        ok, detail = _check_limits(value, limit, tag)
        checks.append(Check("value_limits", ok, detail))
        if not ok:
            return self._deny("write", "value_out_of_range", detail, checks, where)

        ok, detail = self._check_interlocks(device, dev_policy, unit.id, tag.name)
        checks.append(Check("interlocks", ok, detail))
        if not ok:
            code = "interlock_unreadable" if detail.startswith("cannot read") else "interlock_failed"
            return self._deny("write", code, detail, checks, where)

        checks.append(
            Check("register_budget", len(words) <= write.max_registers, f"{len(words)} <= {write.max_registers}")
        )
        if len(words) > write.max_registers:
            return self._deny(
                "write",
                "register_budget",
                f"tag needs {len(words)} registers, the policy allows {write.max_registers}",
                checks,
                where,
            )

        preview = dict(where)
        preview["value"] = value
        preview["words"] = list(words)
        preview["before"] = _safe_read(device, tag.name, unit.id)

        if self.document.mode == "dry-run":
            checks.append(Check("mode", True, "dry-run: the write is not executed"))
            return Decision(
                "write", True, "dry_run", "ok", "dry-run: the write passed every check but was not executed", tuple(checks), preview=preview
            )

        if write.require_confirm:
            checks.append(
                Check(
                    "confirmation",
                    bool(confirm_token) and confirm,
                    "token present and confirmed" if confirm_token and confirm else "missing token or confirm flag",
                )
            )
            if not confirm_token or not confirm:
                return Decision(
                    "write",
                    False,
                    "confirmation_required",
                    "confirmation_required",
                    f"writing {tag.name!r} needs an operator confirmation; retry with confirm=true",
                    tuple(checks),
                    confirm=self._issue_token(device.id, unit.id, tag, value, actor),
                    preview=preview,
                )
            if not self._verify_token(confirm_token, device.id, unit.id, tag, value, actor):
                return self._deny(
                    "write",
                    "invalid_confirmation",
                    "the confirmation token is expired or does not match this write",
                    checks,
                    where,
                )
            checks.append(Check("confirmation_valid", True, "token verified"))

        limiter = self._limiter_for(device.id, write.rate_limit)
        if limiter is not None:
            room, retry_after = limiter.check(f"{unit.id}:{tag.name}")
            checks.append(
                Check("rate_limit", room, f"{write.rate_limit.count} per {write.rate_limit.per_seconds}s")
            )
            if not room:
                decision = self._deny(
                    "write",
                    "rate_limited",
                    f"too many writes to {tag.name!r}; retry in {retry_after}s",
                    checks,
                    where,
                )
                preview["retry_after"] = retry_after
                return replace(decision, preview=preview)

        return Decision("write", True, "allow", "ok", f"write of {tag.name!r} accepted", tuple(checks), preview=preview)

    # -- execution -------------------------------------------------------------
    def execute_write(
        self,
        device: TagDevice,
        tag_name: str,
        value: Any,
        unit_id: int | None = None,
        confirm_token: str | None = None,
        confirm: bool = False,
        actor: str = "agent",
        reason: str = "",
    ) -> WriteOutcome:
        with self._write_lock:
            decision = self.evaluate_write(
                device,
                tag_name,
                value,
                unit_id=unit_id,
                confirm_token=confirm_token,
                confirm=confirm,
                actor=actor,
            )
            base = {
                "event": "write",
                "actor": actor,
                "device": device.id,
                "unit_id": unit_id,
                "tag": tag_name,
                "requested": value,
                "reason": reason,
                "status": decision.status,
                "code": decision.code,
                "message": decision.message,
            }
            if decision.status not in ("allow", "monitored"):
                self.denied += 1
                entry = self._audit({**base, "executed": False})
                return WriteOutcome(decision, None, entry)

            try:
                result = device.write_tag(tag_name, value, unit_id)
            except Exception as exc:  # noqa: BLE001 - a failed write must be audited, not raised
                self.denied += 1
                decision = replace(
                    decision,
                    allowed=False,
                    status="deny",
                    code="device_error",
                    message=f"the device rejected the write: {exc}",
                )
                entry = self._audit({**base, "executed": False, "error": str(exc)})
                return WriteOutcome(decision, None, entry)

            limiter = self._limiter_for(device.id, self.document.device(device.id).write.rate_limit)  # type: ignore[union-attr]
            if limiter is not None:
                limiter.commit(f"{result.unit}:{result.tag}")
            self.allowed += 1
            entry = self._audit(
                {
                    **base,
                    "unit_id": result.unit,
                    "before": result.before,
                    "after": result.after,
                    "words": list(result.words),
                    "verified": result.verified,
                    "executed": True,
                }
            )
            return WriteOutcome(decision, result, entry)

    # -- helpers ---------------------------------------------------------------
    def _check_interlocks(
        self, device: TagDevice, dev_policy: DevicePolicy, unit_id: int, tag_name: str
    ) -> tuple[bool, str]:
        for interlock in dev_policy.interlocks:
            if not interlock.applies_to(tag_name):
                continue
            try:
                actual = device.read_tag(interlock.require_tag).value
            except Exception as exc:  # noqa: BLE001 - fail closed
                return False, f"cannot read interlock tag {interlock.require_tag!r}: {exc}"
            if not interlock.holds(actual):
                expected = f"{interlock.op} {interlock.value}"
                detail = f"{interlock.require_tag} is {actual!r}, expected {expected}"
                if interlock.message:
                    detail = f"{detail}: {interlock.message}"
                return False, detail
        return True, "no interlock applies" if not dev_policy.interlocks else "all interlocks hold"

    def _limiter_for(self, device_id: str, rule: RateLimit | None) -> RateLimiter | None:
        if rule is None:
            return None
        key = (device_id, rule.count, rule.per_seconds)
        if key not in self._limiters:
            self._limiters[key] = RateLimiter(rule, self._clock)
        return self._limiters[key]

    def _audit(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self.audit is None:
            return None
        return self.audit.append(payload)

    def _issue_token(
        self, device_id: str, unit_id: int, tag: Tag, value: Any, actor: str
    ) -> ConfirmTicket:
        expires = time.time() + self.confirm_ttl
        signature = self._sign(device_id, unit_id, tag.name, value, actor, int(expires))
        return ConfirmTicket(
            token=f"v1.{int(expires)}.{signature}",
            expires_at=expires,
            instructions=(
                "Ask the operator to approve this exact write, then call the tool again with "
                "confirm=true and confirm_token set to this token. The token expires shortly and "
                "is bound to the device, tag, value and actor."
            ),
        )

    def _verify_token(
        self, token: str, device_id: str, unit_id: int, tag: Tag, value: Any, actor: str
    ) -> bool:
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return False
        try:
            expires = int(parts[1])
        except ValueError:
            return False
        if expires < time.time():
            return False
        expected = self._sign(device_id, unit_id, tag.name, value, actor, expires)
        return hmac.compare_digest(expected, parts[2])

    def _sign(
        self, device_id: str, unit_id: int, tag_name: str, value: Any, actor: str, expires: int
    ) -> str:
        payload = f"{device_id}|{unit_id}|{tag_name}|{_value_key(value)}|{actor}|{expires}"
        return hmac.new(self._secret, payload.encode("utf-8"), sha256).hexdigest()[:32]

    def _deny(
        self,
        action: str,
        code: str,
        message: str,
        checks: list[Check],
        where: dict[str, Any] | None = None,
    ) -> Decision:
        if not any(not check.ok for check in checks):
            checks = [*checks, Check(code, False, message)]
        return Decision(action, False, "deny", code, message, tuple(checks), preview=where)


def _match(name: str, pattern: str) -> bool:
    import fnmatch

    return fnmatch.fnmatchcase(name, pattern)


def _value_key(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _check_limits(value: Any, limit: LimitSpec | None, tag: Tag) -> tuple[bool, str]:
    if limit is None:
        return True, "no limit configured"
    if limit.allowed is not None:
        if isinstance(value, bool):
            candidates = [candidate for candidate in limit.allowed if isinstance(candidate, bool)]
            if not candidates:
                candidates = [candidate for candidate in limit.allowed if not isinstance(candidate, bool)]
                return (
                    (int(value) in [int(candidate) for candidate in candidates]),
                    f"{value!r} checked against {list(limit.allowed)}",
                )
            if value not in candidates:
                return False, f"{value!r} is not one of the allowed values {list(limit.allowed)}"
        else:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return False, f"{value!r} is not numeric"
            if number not in [float(item) for item in limit.allowed if not isinstance(item, bool)]:
                return False, f"{value!r} is not one of the allowed values {list(limit.allowed)}"
    if isinstance(value, bool):
        return True, "boolean value"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False, f"{value!r} is not numeric"
    if limit.minimum is not None and number < limit.minimum:
        return False, f"{number} is below the policy minimum {limit.minimum}"
    if limit.maximum is not None and number > limit.maximum:
        return False, f"{number} is above the policy maximum {limit.maximum}"
    return True, f"{number} inside {limit.minimum}..{limit.maximum}"


def _safe_read(device: TagDevice, tag_name: str, unit_id: int) -> Any:
    try:
        return device.read_tag(tag_name, unit_id).value
    except Exception:  # noqa: BLE001 - a preview must never break the decision
        return None


__all__ = [
    "Check",
    "ConfirmTicket",
    "Decision",
    "PolicyEngine",
    "RateLimiter",
    "WriteOutcome",
]
