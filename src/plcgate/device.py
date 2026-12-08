"""Device abstraction: register map plus a way to reach the device.

``AreaIO`` is the narrow waist. A :class:`StoreIO` reads a local data store
(the simulator), a :class:`PduIO` reads a remote device over Modbus. Everything
above this line (tags, policy, MCP) is identical for both.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from . import __version__
from .client import ModbusClient
from .errors import ConfigError, PlcgateError
from .modbus.datastore import DataStore
from .modbus.transport import Transport
from .model import DeviceConfig, Tag


@runtime_checkable
class AreaIO(Protocol):
    def read(self, unit: int, area: str, address: int, count: int) -> list[int]: ...

    def write(self, unit: int, area: str, address: int, values: Sequence[int]) -> None: ...


class StoreIO:
    """Talks to an in-process :class:`DataStore` (the simulator)."""

    def __init__(self, store: DataStore) -> None:
        self.store = store

    def read(self, unit: int, area: str, address: int, count: int) -> list[int]:
        if area in ("coil", "discrete"):
            return self.store.read_bits(area, address, count)
        return self.store.read_registers(area, address, count)

    def write(self, unit: int, area: str, address: int, values: Sequence[int]) -> None:
        if area == "coil":
            self.store.write_bits("coil", address, list(values))
        else:
            self.store.write_registers("holding", address, list(values))


class PduIO:
    """Talks to a real (or simulated) device over a Modbus transport."""

    def __init__(self, transport: Transport) -> None:
        self.transport = transport
        self._lock = threading.Lock()

    def _client(self, unit: int) -> ModbusClient:
        return ModbusClient(self.transport, unit)

    def read(self, unit: int, area: str, address: int, count: int) -> list[int]:
        return self._client(unit).read_area(area, address, count)

    def write(self, unit: int, area: str, address: int, values: Sequence[int]) -> None:
        self._client(unit).write_area(area, address, [int(value) for value in values])

    def close(self) -> None:
        self.transport.close()


@dataclass(frozen=True)
class TagReading:
    device: str
    unit: int
    tag: str
    value: bool | float | int | None
    raw: tuple[int, ...]
    area: str
    address: int
    engineering_unit: str = ""
    quality: str = "good"
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "device": self.device,
            "unit_id": self.unit,
            "tag": self.tag,
            "value": self.value,
            "quality": self.quality,
            "area": self.area,
            "address": self.address,
            "raw": list(self.raw),
            "ts": round(self.timestamp, 3),
        }
        if self.engineering_unit:
            payload["unit"] = self.engineering_unit
        return payload


@dataclass(frozen=True)
class TagWriteResult:
    device: str
    unit: int
    tag: str
    requested: Any
    before: bool | float | int | None
    after: bool | float | int | None
    words: tuple[int, ...]
    area: str
    address: int
    verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "device": self.device,
            "unit_id": self.unit,
            "tag": self.tag,
            "area": self.area,
            "address": self.address,
            "requested": self.requested,
            "before": self.before,
            "after": self.after,
            "words": list(self.words),
            "verified": self.verified,
        }


class TagDevice:
    """A device config bound to an :class:`AreaIO`."""

    def __init__(self, config: DeviceConfig, io: AreaIO) -> None:
        self.config = config
        self.io = io

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def stores(self) -> dict[int, DataStore]:
        """Per-unit stores when this device is local, empty for remote devices."""
        return getattr(self.io, "stores", {})

    # -- construction helpers --------------------------------------------------
    @classmethod
    def local(cls, config: DeviceConfig) -> TagDevice:
        from .config import build_stores

        stores = build_stores(config)
        default_unit = min(stores)
        # A TagDevice may span several units; each needs its own store, so the
        # local flavour keeps a mapping and adapts it to the AreaIO interface.
        return cls(config, _MultiStoreIO(stores, default_unit))

    @classmethod
    def remote(cls, config: DeviceConfig, transport: Transport) -> TagDevice:
        return cls(config, PduIO(transport))

    # -- reads -----------------------------------------------------------------
    def read_tag(self, name: str, unit_id: int | None = None) -> TagReading:
        readings, errors = self.read_many([name], unit_id=unit_id)
        if errors:
            failure = errors[0].get("exception")
            if isinstance(failure, Exception):
                raise failure
            raise PlcgateError(str(errors[0].get("error", "unknown read failure")))
        return readings[0]

    def read_many(
        self, names: Iterable[str] | None, unit_id: int | None = None
    ) -> tuple[list[TagReading], list[dict[str, Any]]]:
        """Read tags, merging contiguous addresses into as few requests as possible."""
        unit_ids = [unit_id] if unit_id is not None else sorted(self.config.units)
        readings: list[TagReading] = []
        errors: list[dict[str, Any]] = []
        for uid in unit_ids:
            unit = self.config.unit(uid)
            selected = (
                [unit.tag(name) for name in names]
                if names is not None
                else [unit.tags[name] for name in unit.tag_names]
            )
            for block in plan_blocks(selected):
                area, start, count, tags = block
                try:
                    words = self.io.read(uid, area, start, count)
                except Exception as exc:  # noqa: BLE001 - one bad block must not kill the batch
                    for tag in tags:
                        errors.append(
                            {
                                "device": self.id,
                                "unit_id": uid,
                                "tag": tag.name,
                                "error": str(exc),
                                "exception": exc,
                            }
                        )
                    continue
                for tag in tags:
                    offset = tag.address - start
                    raw = tuple(words[offset : offset + tag.words])
                    try:
                        value = tag.decode(raw)
                        quality = "good"
                    except Exception as exc:  # noqa: BLE001
                        value, quality = None, f"bad: {exc}"
                        errors.append(
                            {
                                "device": self.id,
                                "unit_id": uid,
                                "tag": tag.name,
                                "error": str(exc),
                                "exception": exc,
                            }
                        )
                    readings.append(
                        TagReading(
                            device=self.id,
                            unit=uid,
                            tag=tag.name,
                            value=value,
                            raw=raw,
                            area=tag.area,
                            address=tag.address,
                            engineering_unit=tag.unit,
                            quality=quality,
                        )
                    )
        order = {name: index for index, name in enumerate(names or [])}
        if order:
            readings.sort(key=lambda r: (order.get(r.tag, len(order)), r.unit))
        return readings, errors

    def read_area(self, area: str, address: int, count: int, unit_id: int | None = None) -> list[int]:
        uid = unit_id if unit_id is not None else self.config.default_unit.id
        return self.io.read(uid, area, address, count)

    # -- writes ----------------------------------------------------------------
    def write_tag(self, name: str, value: Any, unit_id: int | None = None) -> TagWriteResult:
        unit, tag = self.config.find(name, unit_id)
        if not tag.writable:
            raise ConfigError(f"tag {name!r} is read-only ({tag.area} area)")
        before = self.read_tag(name, unit.id).value
        words = tag.encode(value)
        self.io.write(unit.id, tag.area, tag.address, words)
        after_reading = self.read_tag(name, unit.id)
        return TagWriteResult(
            device=self.id,
            unit=unit.id,
            tag=name,
            requested=value,
            before=before,
            after=after_reading.value,
            words=tuple(words),
            area=tag.area,
            address=tag.address,
            verified=_same_value(after_reading.value, value),
        )

    # -- introspection ---------------------------------------------------------
    def map_document(self, unit_id: int | None = None) -> dict[str, Any]:
        units = [self.config.unit(unit_id)] if unit_id is not None else [
            self.config.units[uid] for uid in sorted(self.config.units)
        ]
        return {
            "device": self.id,
            "name": self.name,
            "description": self.config.description,
            "generator": f"plcgate {__version__}",
            "units": [
                {
                    "id": unit.id,
                    "name": unit.name,
                    "tags": [
                        {
                            "name": tag.name,
                            "area": tag.area,
                            "address": tag.address,
                            "type": tag.type,
                            "words": tag.words,
                            "writable": tag.writable,
                            "scale": tag.scale,
                            "offset": tag.offset,
                            "unit": tag.unit,
                            "description": tag.description,
                            "minimum": tag.minimum,
                            "maximum": tag.maximum,
                        }
                        for tag in unit.tags_in("coil")
                        + unit.tags_in("discrete")
                        + unit.tags_in("holding")
                        + unit.tags_in("input")
                    ],
                }
                for unit in units
            ],
        }

    def close(self) -> None:
        close = getattr(self.io, "close", None)
        if callable(close):
            close()


class _MultiStoreIO:
    """Adapts a dict of per-unit stores to the single-store AreaIO interface."""

    def __init__(self, stores: dict[int, DataStore], default_unit: int) -> None:
        self.stores = stores
        self._default_unit = default_unit

    def _store(self, unit: int) -> DataStore:
        try:
            return self.stores[unit]
        except KeyError:
            raise ConfigError(f"no store for unit {unit}") from None

    def read(self, unit: int, area: str, address: int, count: int) -> list[int]:
        store = self._store(unit)
        if area in ("coil", "discrete"):
            return store.read_bits(area, address, count)
        return store.read_registers(area, address, count)

    def write(self, unit: int, area: str, address: int, values: Sequence[int]) -> None:
        store = self._store(unit)
        if area == "coil":
            store.write_bits("coil", int(address), list(values))
        else:
            store.write_registers("holding", int(address), list(values))


def plan_blocks(tags: Sequence[Tag], max_registers: int = 125, max_bits: int = 2000) -> list[tuple[str, int, int, list[Tag]]]:
    """Group tags into contiguous read blocks, preserving the Modbus limits."""
    blocks: list[tuple[str, int, int, list[Tag]]] = []
    for area in ("coil", "discrete", "holding", "input"):
        area_tags = sorted((tag for tag in tags if tag.area == area), key=lambda t: t.address)
        if not area_tags:
            continue
        limit = max_bits if area in ("coil", "discrete") else max_registers
        current: list[Tag] = []
        start = 0
        end = 0
        for tag in area_tags:
            if not current:
                current, start, end = [tag], tag.address, tag.end_address
                continue
            if tag.address <= end + 1 and tag.end_address - start + 1 <= limit:
                current.append(tag)
                end = max(end, tag.end_address)
                continue
            blocks.append((area, start, end - start + 1, current))
            current, start, end = [tag], tag.address, tag.end_address
        if current:
            blocks.append((area, start, end - start + 1, current))
    return blocks


def _same_value(actual: Any, requested: Any) -> bool:
    if isinstance(actual, bool) or isinstance(requested, bool):
        return bool(actual) == bool(requested)
    try:
        return abs(float(actual) - float(requested)) <= max(1e-6, abs(float(requested)) * 1e-6)
    except (TypeError, ValueError):
        return actual == requested


__all__ = [
    "AreaIO",
    "PduIO",
    "StoreIO",
    "TagDevice",
    "TagReading",
    "TagWriteResult",
    "plan_blocks",
]
