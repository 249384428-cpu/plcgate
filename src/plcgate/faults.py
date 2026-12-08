"""Deterministic fault injection for the simulator.

Testing a SCADA or agent integration against a perfect server proves very
little. These rules make the simulator behave like a real plant: dropped
frames, slow answers, exception codes, corrupted payloads and duplicated
responses, all reproducible from a seed.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import SERVER_DEVICE_FAILURE, ConfigError

ACTIONS = ("drop", "delay", "exception", "corrupt", "duplicate")


@dataclass
class FaultRule:
    action: str
    name: str = ""
    function: int | None = None
    unit: int | None = None
    probability: float = 1.0
    every: int | None = None
    delay_ms: float = 0.0
    code: int = SERVER_DEVICE_FAILURE
    limit: int | None = None
    applied: int = field(default=0, init=False, repr=False)
    matched: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ConfigError(f"fault action {self.action!r} must be one of {', '.join(ACTIONS)}")
        if not 0.0 <= self.probability <= 1.0:
            raise ConfigError(f"fault {self.name or self.action}: probability must be 0..1")
        if self.every is not None and self.every < 1:
            raise ConfigError(f"fault {self.name or self.action}: every must be >= 1")
        if not self.name:
            self.name = self.action

    def matches(self, unit: int, function: int) -> bool:
        return (self.unit is None or self.unit == unit) and (
            self.function is None or self.function == function
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "action": self.action,
            "function": self.function,
            "unit": self.unit,
            "probability": self.probability,
            "every": self.every,
            "delay_ms": self.delay_ms,
            "code": self.code,
            "limit": self.limit,
            "matched": self.matched,
            "applied": self.applied,
        }


@dataclass
class FaultOutcome:
    pdu: bytes | None
    delay: float = 0.0
    duplicates: int = 0
    rule: str | None = None
    action: str | None = None

    @property
    def dropped(self) -> bool:
        return self.pdu is None


class FaultInjector:
    """Applies the first matching rule to a response PDU."""

    def __init__(self, rules: list[FaultRule] | None = None, seed: int = 0) -> None:
        self.rules = list(rules or [])
        self.seed = seed
        self._rng = random.Random(seed)

    @classmethod
    def from_json(cls, path: str | Path) -> FaultInjector:
        path = Path(path)
        if not path.exists():
            raise ConfigError(f"faults file not found: {path}")
        try:
            document = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path.name}: invalid JSON at line {exc.lineno}: {exc.msg}") from exc
        return cls.from_dict(document, source=path.name)

    @classmethod
    def from_dict(cls, document: Any, source: str = "<dict>") -> FaultInjector:
        if isinstance(document, list):
            document = {"rules": document}
        if not isinstance(document, dict):
            raise ConfigError(f"{source}: faults must be an object or a list")
        rules = []
        for index, raw in enumerate(document.get("rules", [])):
            if not isinstance(raw, dict):
                raise ConfigError(f"{source}: rules[{index}] must be an object")
            rules.append(
                FaultRule(
                    action=str(raw.get("action", "")).lower(),
                    name=str(raw.get("name", "")),
                    function=_opt_int(raw.get("function", raw.get("fc"))),
                    unit=_opt_int(raw.get("unit")),
                    probability=float(raw.get("probability", 1.0)),
                    every=_opt_int(raw.get("every")),
                    delay_ms=float(raw.get("delay_ms", raw.get("delay", 0.0))),
                    code=int(raw.get("code", SERVER_DEVICE_FAILURE)),
                    limit=_opt_int(raw.get("limit")),
                )
            )
        return cls(rules, seed=int(document.get("seed", 0)))

    def apply(self, unit: int, function: int, response: bytes) -> FaultOutcome:
        for rule in self.rules:
            if rule.limit is not None and rule.applied >= rule.limit:
                continue
            if not rule.matches(unit, function):
                continue
            rule.matched += 1
            if rule.every is not None and rule.matched % rule.every != 0:
                continue
            if self._rng.random() >= rule.probability:
                continue
            rule.applied += 1
            return self._build(rule, response)
        return FaultOutcome(response)

    def _build(self, rule: FaultRule, response: bytes) -> FaultOutcome:
        if rule.action == "drop":
            return FaultOutcome(None, rule=rule.name, action=rule.action)
        if rule.action == "delay":
            return FaultOutcome(response, delay=rule.delay_ms / 1000.0, rule=rule.name, action=rule.action)
        if rule.action == "exception":
            from .modbus.pdu import build_exception

            fc = response[0] if response else 0
            return FaultOutcome(
                build_exception(fc & 0x7F, rule.code), rule=rule.name, action=rule.action
            )
        if rule.action == "corrupt":
            return FaultOutcome(
                _flip_bit(response, self._rng), rule=rule.name, action=rule.action
            )
        return FaultOutcome(response, duplicates=1, rule=rule.name, action=rule.action)

    def stats(self) -> list[dict[str, Any]]:
        return [rule.to_dict() for rule in self.rules]


def _flip_bit(response: bytes, rng: random.Random) -> bytes:
    if not response:
        return response
    payload = bytearray(response)
    index = rng.randrange(1, len(payload)) if len(payload) > 1 else 0
    payload[index] ^= 1 << rng.randrange(8)
    return bytes(payload)


def _opt_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"expected an integer, got {value!r}") from exc


__all__ = ["ACTIONS", "FaultInjector", "FaultOutcome", "FaultRule"]
