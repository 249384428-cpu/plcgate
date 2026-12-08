"""Register map model: tags, units and devices.

A tag is one named slice of the Modbus address space plus the engineering
conversion that makes it readable by a human (or an agent): raw word -> value
via ``value = raw * scale + offset``.
"""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field

from .errors import ConfigError

AREA_ALIASES = {
    "coil": "coil",
    "coils": "coil",
    "do": "coil",
    "discrete": "discrete",
    "discrete_input": "discrete",
    "discrete_inputs": "discrete",
    "di": "discrete",
    "holding": "holding",
    "holding_register": "holding",
    "holding_registers": "holding",
    "hr": "holding",
    "register": "holding",
    "input": "input",
    "input_register": "input",
    "input_registers": "input",
    "ir": "input",
}

TYPES = ("bool", "uint16", "int16", "uint32", "int32", "float32")
WORD_COUNT = {
    "bool": 1,
    "uint16": 1,
    "int16": 1,
    "uint32": 2,
    "int32": 2,
    "float32": 2,
}
NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

UINT16_MAX = 0xFFFF
INT16_MIN, INT16_MAX = -0x8000, 0x7FFF
UINT32_MAX = 0xFFFFFFFF
INT32_MIN, INT32_MAX = -0x80000000, 0x7FFFFFFF


def normalise_area(value: str) -> str:
    area = AREA_ALIASES.get(str(value).strip().lower())
    if area is None:
        raise ConfigError(
            f"unknown area {value!r}; use one of coil, discrete, holding, input"
        )
    return area


@dataclass(frozen=True)
class Tag:
    name: str
    area: str
    address: int
    type: str = "uint16"
    scale: float = 1.0
    offset: float = 0.0
    unit: str = ""
    description: str = ""
    writable: bool = False
    minimum: float | None = None
    maximum: float | None = None
    word_order: str = "big"

    def __post_init__(self) -> None:
        if not NAME_RE.match(self.name):
            raise ConfigError(f"tag name {self.name!r} must match {NAME_RE.pattern}")
        if self.area not in ("coil", "discrete", "holding", "input"):
            raise ConfigError(f"tag {self.name}: unknown area {self.area!r}")
        if self.type not in TYPES:
            raise ConfigError(f"tag {self.name}: unknown type {self.type!r}")
        if not 0 <= self.address <= 0xFFFF:
            raise ConfigError(f"tag {self.name}: address {self.address} is outside 0..65535")
        if self.word_order not in ("big", "little"):
            raise ConfigError(f"tag {self.name}: word_order must be 'big' or 'little'")
        bits = self.area in ("coil", "discrete")
        if bits and self.type != "bool":
            raise ConfigError(f"tag {self.name}: bit areas only support type 'bool'")
        if not bits and self.type == "bool":
            raise ConfigError(f"tag {self.name}: type 'bool' needs a coil or discrete area")
        if self.scale == 0:
            raise ConfigError(f"tag {self.name}: scale must not be 0")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ConfigError(f"tag {self.name}: minimum {self.minimum} > maximum {self.maximum}")

    @property
    def words(self) -> int:
        return WORD_COUNT[self.type]

    @property
    def end_address(self) -> int:
        return self.address + self.words - 1

    @property
    def is_bit(self) -> bool:
        return self.area in ("coil", "discrete")

    def decode(self, words: Sequence[int]) -> bool | float | int:
        if len(words) < self.words:
            raise ValueError(f"tag {self.name} needs {self.words} words, got {len(words)}")
        if self.type == "bool":
            return bool(words[0])
        raw = _combine(words, self.type, self.word_order)
        if self.type == "float32":
            if self.scale == 1.0 and not self.offset:
                return _clean_float(raw)
            return _clean_float(raw * self.scale + self.offset)
        value = raw * self.scale + self.offset
        if self.type in ("uint16", "int16", "uint32", "int32") and self.scale == 1.0 and not self.offset:
            return int(raw)
        return _clean_float(value)

    def encode(self, value: float | int | bool) -> list[int]:
        if self.type == "bool":
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ("1", "true", "on", "yes"):
                    return [1]
                if lowered in ("0", "false", "off", "no"):
                    return [0]
                raise ConfigError(f"tag {self.name}: {value!r} is not a boolean")
            return [1 if value else 0]

        if isinstance(value, bool):
            number = float(value)
        else:
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"tag {self.name}: {value!r} is not a number") from exc
        if math.isnan(number) or math.isinf(number):
            raise ConfigError(f"tag {self.name}: {value!r} is not a finite number")
        if self.minimum is not None and number < self.minimum:
            raise ConfigError(
                f"tag {self.name}: {number} is below the configured minimum {self.minimum}"
            )
        if self.maximum is not None and number > self.maximum:
            raise ConfigError(
                f"tag {self.name}: {number} is above the configured maximum {self.maximum}"
            )

        raw = (number - self.offset) / self.scale
        if self.type == "float32":
            return _split(struct.pack(">f", raw), self.word_order)
        rounded = round(raw)
        if abs(raw - rounded) > 1e-6:
            raise ConfigError(
                f"tag {self.name}: {number} is not representable with scale {self.scale} "
                f"(raw would be {raw})"
            )
        if self.type == "uint16" and not 0 <= rounded <= UINT16_MAX:
            raise ConfigError(f"tag {self.name}: raw {rounded} is outside 0..65535")
        if self.type == "int16" and not INT16_MIN <= rounded <= INT16_MAX:
            raise ConfigError(f"tag {self.name}: raw {rounded} is outside int16")
        if self.type == "uint32" and not 0 <= rounded <= UINT32_MAX:
            raise ConfigError(f"tag {self.name}: raw {rounded} is outside uint32")
        if self.type == "int32" and not INT32_MIN <= rounded <= INT32_MAX:
            raise ConfigError(f"tag {self.name}: raw {rounded} is outside int32")
        if self.type in ("int16", "int32") and rounded < 0:
            payload = int(rounded).to_bytes(4, "big", signed=True)
        else:
            payload = int(rounded).to_bytes(4, "big", signed=False)
        return _split(payload, self.word_order)[-self.words :]


def _combine(words: Sequence[int], tag_type: str, word_order: str) -> float:
    if tag_type in ("uint16", "int16"):
        return words[0] - 0x10000 if tag_type == "int16" and words[0] >= 0x8000 else words[0]
    hi, lo = (words[0], words[1]) if word_order == "big" else (words[1], words[0])
    raw_bytes = ((hi & 0xFFFF) << 16 | (lo & 0xFFFF)).to_bytes(4, "big")
    if tag_type == "float32":
        return struct.unpack(">f", raw_bytes)[0]
    value = int.from_bytes(raw_bytes, "big", signed=(tag_type == "int32"))
    return value


def _split(raw_bytes: bytes, word_order: str) -> list[int]:
    hi = int.from_bytes(raw_bytes[0:2], "big")
    lo = int.from_bytes(raw_bytes[2:4], "big")
    return [hi, lo] if word_order == "big" else [lo, hi]


def _clean_float(value: float) -> float:
    rounded = round(value, 9)
    return int(rounded) if rounded == int(rounded) and abs(rounded) < 1e15 else rounded


@dataclass(frozen=True)
class Unit:
    """One Modbus slave: unit id, tag catalogue and address space size."""

    id: int
    name: str
    tags: dict[str, Tag] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)

    @property
    def tag_names(self) -> list[str]:
        return sorted(self.tags)

    def tag(self, name: str) -> Tag:
        try:
            return self.tags[name]
        except KeyError:
            close = [candidate for candidate in self.tags if name.lower() in candidate.lower()]
            hint = f"; did you mean {', '.join(sorted(close)[:4])}?" if close else ""
            raise ConfigError(f"unit {self.id} has no tag {name!r}{hint}") from None

    def tags_in(self, area: str) -> list[Tag]:
        return sorted((tag for tag in self.tags.values() if tag.area == area), key=lambda t: t.address)

    def size_for(self, area: str) -> int:
        if area in self.sizes:
            return self.sizes[area]
        highest = max((tag.end_address + 1 for tag in self.tags.values() if tag.area == area), default=0)
        return max(highest, 1)


@dataclass(frozen=True)
class DeviceConfig:
    """A device holds one or more units, each with its own tag catalogue."""

    id: str
    name: str
    units: dict[int, Unit] = field(default_factory=dict)
    description: str = ""
    target: str | None = None
    simulation: dict = field(default_factory=dict)

    def unit(self, unit_id: int) -> Unit:
        try:
            return self.units[unit_id]
        except KeyError:
            known = ", ".join(str(uid) for uid in sorted(self.units))
            raise ConfigError(f"device {self.id!r} has no unit {unit_id} (configured: {known})") from None

    @property
    def default_unit(self) -> Unit:
        return self.units[min(self.units)]

    def find(self, tag_name: str, unit_id: int | None = None) -> tuple[Unit, Tag]:
        if unit_id is not None:
            unit = self.unit(unit_id)
            return unit, unit.tag(tag_name)
        hits = [(unit, unit.tags[tag_name]) for unit in self.units.values() if tag_name in unit.tags]
        if not hits:
            raise ConfigError(f"device {self.id!r} has no tag {tag_name!r}")
        if len(hits) > 1:
            units = ", ".join(str(unit.id) for unit, _ in hits)
            raise ConfigError(f"tag {tag_name!r} exists on several units ({units}); pass a unit id")
        return hits[0]

    @property
    def tag_count(self) -> int:
        return sum(len(unit.tags) for unit in self.units.values())
