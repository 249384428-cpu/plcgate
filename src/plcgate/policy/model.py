"""Policy document model and JSON parsing.

The policy file is what an engineer reviews before letting an agent near a
plant. It is deliberately explicit: nothing is writable unless it is named,
every dangerous write can require a second, human-driven confirmation, and
interlocks are expressed as ordinary tag comparisons.
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ConfigError

ALL_AREAS = frozenset({"coil", "discrete", "holding", "input"})
MODES = ("enforce", "monitor", "dry-run")
COMPARATORS = ("equals", "not_equals", "gt", "gte", "lt", "lte", "in", "not_in")


@dataclass(frozen=True)
class RateLimit:
    count: int
    per_seconds: float

    def __post_init__(self) -> None:
        if self.count < 1:
            raise ConfigError("rate_limit.count must be >= 1")
        if self.per_seconds <= 0:
            raise ConfigError("rate_limit.per_seconds must be > 0")


@dataclass(frozen=True)
class LimitSpec:
    minimum: float | None = None
    maximum: float | None = None
    allowed: tuple[float | int | bool | str, ...] | None = None


@dataclass(frozen=True)
class ReadPolicy:
    areas: frozenset[str] = ALL_AREAS
    max_count: int = 125
    max_tags: int = 64


@dataclass(frozen=True)
class WritePolicy:
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    require_confirm: bool = True
    max_registers: int = 123
    rate_limit: RateLimit | None = None
    limits: Mapping[str, LimitSpec] = field(default_factory=dict)

    def allows(self, tag_name: str) -> bool:
        if any(fnmatch.fnmatchcase(tag_name, pattern) for pattern in self.deny):
            return False
        if not self.allow:
            return False
        return any(fnmatch.fnmatchcase(tag_name, pattern) for pattern in self.allow)

    def limit_for(self, tag_name: str) -> LimitSpec | None:
        for pattern, spec in self.limits.items():
            if fnmatch.fnmatchcase(tag_name, pattern):
                return spec
        return None


@dataclass(frozen=True)
class Interlock:
    writing: tuple[str, ...]
    require_tag: str
    op: str = "equals"
    value: Any = True
    message: str = ""

    def applies_to(self, tag_name: str) -> bool:
        return any(fnmatch.fnmatchcase(tag_name, pattern) for pattern in self.writing)

    def holds(self, actual: Any) -> bool:
        expected = self.value
        try:
            if self.op == "equals":
                return bool(actual) == bool(expected) if isinstance(expected, bool) else actual == expected
            if self.op == "not_equals":
                return actual != expected
            if self.op == "gt":
                return float(actual) > float(expected)
            if self.op == "gte":
                return float(actual) >= float(expected)
            if self.op == "lt":
                return float(actual) < float(expected)
            if self.op == "lte":
                return float(actual) <= float(expected)
            if self.op == "in":
                return actual in expected
            if self.op == "not_in":
                return actual not in expected
        except (TypeError, ValueError):
            return False
        return False


@dataclass(frozen=True)
class DevicePolicy:
    units: frozenset[int] | None = None
    read: ReadPolicy = field(default_factory=ReadPolicy)
    write: WritePolicy = field(default_factory=WritePolicy)
    interlocks: tuple[Interlock, ...] = ()

    def unit_allowed(self, unit_id: int) -> bool:
        return self.units is None or unit_id in self.units


@dataclass(frozen=True)
class PolicyDocument:
    mode: str = "enforce"
    devices: Mapping[str, DevicePolicy] = field(default_factory=dict)
    audit_reads: bool = False
    lockout_path: str | None = None
    source: str = "<default>"

    def device(self, device_id: str) -> DevicePolicy | None:
        if device_id in self.devices:
            return self.devices[device_id]
        return self.devices.get("*")

    @classmethod
    def default(cls) -> PolicyDocument:
        """Fail closed: reads allowed, every write denied until a policy says otherwise."""
        return cls(devices={"*": DevicePolicy()}, source="<default: reads only>")


def load_policy(path: str | Path) -> PolicyDocument:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"policy file not found: {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path.name}: invalid JSON at line {exc.lineno}: {exc.msg}") from exc
    return parse_policy(document, source=path.name)


def parse_policy(document: Any, source: str = "<dict>") -> PolicyDocument:
    if not isinstance(document, dict):
        raise ConfigError(f"{source}: a policy must be a JSON object")
    mode = str(document.get("mode", "enforce")).lower()
    if mode not in MODES:
        raise ConfigError(f"{source}: mode {mode!r} must be one of {', '.join(MODES)}")

    raw_devices = document.get("devices", {"*": {}})
    if not isinstance(raw_devices, dict) or not raw_devices:
        raise ConfigError(f"{source}: 'devices' must be a non-empty object")
    devices = {
        str(device_id): _parse_device_policy(raw, source, str(device_id))
        for device_id, raw in raw_devices.items()
    }

    audit = document.get("audit", {})
    if not isinstance(audit, dict):
        raise ConfigError(f"{source}: 'audit' must be an object")
    lockout = document.get("lockout_file", audit.get("lockout_file"))
    if lockout is not None and not isinstance(lockout, str):
        raise ConfigError(f"{source}: 'lockout_file' must be a path")

    return PolicyDocument(
        mode=mode,
        devices=devices,
        audit_reads=bool(audit.get("reads", False)),
        lockout_path=lockout,
        source=source,
    )


def _parse_device_policy(raw: Any, source: str, device_id: str) -> DevicePolicy:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: devices.{device_id} must be an object")
    where = f"{source}: devices.{device_id}"

    units: frozenset[int] | None = None
    if raw.get("units") is not None:
        raw_units = raw["units"]
        if not isinstance(raw_units, list) or not raw_units:
            raise ConfigError(f"{where}.units must be a non-empty list")
        try:
            units = frozenset(int(unit) for unit in raw_units)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{where}.units must contain integers") from exc

    read = _parse_read(raw.get("read", {}), where)
    write = _parse_write(raw.get("write", {}), where)

    raw_interlocks = raw.get("interlocks", [])
    if not isinstance(raw_interlocks, list):
        raise ConfigError(f"{where}.interlocks must be a list")
    interlocks = []
    for index, raw_interlock in enumerate(raw_interlocks):
        interlocks.append(_parse_interlock(raw_interlock, f"{where}.interlocks[{index}]"))
    return DevicePolicy(units=units, read=read, write=write, interlocks=tuple(interlocks))


def _parse_read(raw: Any, where: str) -> ReadPolicy:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}.read must be an object")
    areas = ALL_AREAS
    if raw.get("areas") is not None:
        raw_areas = raw["areas"]
        if not isinstance(raw_areas, list) or not raw_areas:
            raise ConfigError(f"{where}.read.areas must be a non-empty list")
        areas = frozenset(str(area).lower() for area in raw_areas)
        unknown = areas - ALL_AREAS
        if unknown:
            raise ConfigError(f"{where}.read.areas has unknown areas: {', '.join(sorted(unknown))}")
    return ReadPolicy(
        areas=areas,
        max_count=int(raw.get("max_count", 125)),
        max_tags=int(raw.get("max_tags", 64)),
    )


def _parse_write(raw: Any, where: str) -> WritePolicy:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}.write must be an object")
    allow = _string_tuple(raw.get("allow", []), f"{where}.write.allow")
    deny = _string_tuple(raw.get("deny", []), f"{where}.write.deny")
    rate = None
    if raw.get("rate_limit") is not None:
        raw_rate = raw["rate_limit"]
        if not isinstance(raw_rate, dict):
            raise ConfigError(f"{where}.write.rate_limit must be an object")
        rate = RateLimit(
            count=int(raw_rate.get("count", 1)),
            per_seconds=float(raw_rate.get("per_seconds", 60)),
        )
    limits: dict[str, LimitSpec] = {}
    raw_limits = raw.get("limits", {})
    if not isinstance(raw_limits, dict):
        raise ConfigError(f"{where}.write.limits must be an object")
    for pattern, spec in raw_limits.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"{where}.write.limits.{pattern} must be an object")
        allowed_values = spec.get("values")
        if allowed_values is not None and not isinstance(allowed_values, list):
            raise ConfigError(f"{where}.write.limits.{pattern}.values must be a list")
        limits[str(pattern)] = LimitSpec(
            minimum=None if spec.get("min") is None else float(spec["min"]),
            maximum=None if spec.get("max") is None else float(spec["max"]),
            allowed=None if allowed_values is None else tuple(allowed_values),
        )
    return WritePolicy(
        allow=allow,
        deny=deny,
        require_confirm=bool(raw.get("require_confirm", True)),
        max_registers=int(raw.get("max_registers", 123)),
        rate_limit=rate,
        limits=limits,
    )


def _parse_interlock(raw: Any, where: str) -> Interlock:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    writing = raw.get("writing", raw.get("when_writing"))
    if isinstance(writing, str):
        writing = [writing]
    if not isinstance(writing, list) or not writing:
        raise ConfigError(f"{where}.writing must be a string or a list of tag patterns")
    require_tag = raw.get("require_tag", raw.get("require"))
    if isinstance(require_tag, dict):
        require_tag = require_tag.get("tag")
    if not isinstance(require_tag, str) or not require_tag:
        raise ConfigError(f"{where}.require_tag must be a tag name")
    op = str(raw.get("op", "equals")).lower()
    if op not in COMPARATORS:
        raise ConfigError(f"{where}.op {op!r} must be one of {', '.join(COMPARATORS)}")
    return Interlock(
        writing=tuple(str(pattern) for pattern in writing),
        require_tag=require_tag,
        op=op,
        value=raw.get("value", raw.get("equals", True)),
        message=str(raw.get("message", "")),
    )


def _string_tuple(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{where} must be a string or a list of strings")
    return tuple(value)


__all__ = [
    "ALL_AREAS",
    "COMPARATORS",
    "DevicePolicy",
    "Interlock",
    "LimitSpec",
    "MODES",
    "PolicyDocument",
    "RateLimit",
    "ReadPolicy",
    "WritePolicy",
    "load_policy",
    "parse_policy",
]
