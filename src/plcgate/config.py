"""Loading and validating register map files.

The canonical format is JSON because it needs no third party parser. YAML is
accepted when PyYAML happens to be installed (``pip install 'plcgate[yaml]'``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import ConfigError
from .model import DeviceConfig, Tag, Unit, normalise_area

DEFAULT_AREA_SIZE = 10000


def load_map(path: str | Path) -> DeviceConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"register map not found: {path}")
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ConfigError(
                f"{path.name}: YAML needs PyYAML, install 'plcgate[yaml]' or convert the map to JSON"
            ) from exc
        document = yaml.safe_load(text)
    else:
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path.name}: invalid JSON at line {exc.lineno}: {exc.msg}") from exc
    return parse_device(document, source=path.name)


def parse_device(document: Any, source: str = "<dict>") -> DeviceConfig:
    if not isinstance(document, dict):
        raise ConfigError(f"{source}: a register map must be a JSON object")
    device_id = _require_str(document, "id", source)
    name = document.get("name") or device_id
    if not isinstance(name, str):
        raise ConfigError(f"{source}: 'name' must be a string")
    raw_units = document.get("units")
    if not isinstance(raw_units, list) or not raw_units:
        raise ConfigError(f"{source}: 'units' must be a non-empty list")

    units: dict[int, Unit] = {}
    for index, raw_unit in enumerate(raw_units):
        unit = _parse_unit(raw_unit, source, index)
        if unit.id in units:
            raise ConfigError(f"{source}: duplicate unit id {unit.id}")
        units[unit.id] = unit

    target = document.get("target")
    if target is not None and not isinstance(target, str):
        raise ConfigError(f"{source}: 'target' must be a string like tcp://192.168.0.10:502")
    simulation = document.get("simulation", {})
    if simulation is None:
        simulation = {}
    if not isinstance(simulation, dict):
        raise ConfigError(f"{source}: 'simulation' must be an object")
    return DeviceConfig(
        id=device_id,
        name=name,
        units=units,
        description=str(document.get("description", "")),
        target=target,
        simulation=simulation,
    )


def _parse_unit(raw: Any, source: str, index: int) -> Unit:
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: units[{index}] must be an object")
    unit_id = raw.get("id", index + 1)
    if not isinstance(unit_id, int) or not 0 <= unit_id <= 255:
        raise ConfigError(f"{source}: units[{index}].id must be an integer 0..255")
    where = f"{source}: unit {unit_id}"
    name = raw.get("name") or f"unit-{unit_id}"
    if not isinstance(name, str):
        raise ConfigError(f"{where}: 'name' must be a string")

    sizes: dict[str, int] = {}
    raw_sizes = raw.get("sizes", {})
    if not isinstance(raw_sizes, dict):
        raise ConfigError(f"{where}: 'sizes' must be an object")
    for key, value in raw_sizes.items():
        area = normalise_area(key)
        if not isinstance(value, int) or value < 1:
            raise ConfigError(f"{where}: sizes.{key} must be a positive integer")
        sizes[area] = value

    raw_tags = raw.get("tags")
    if not isinstance(raw_tags, list) or not raw_tags:
        raise ConfigError(f"{where}: 'tags' must be a non-empty list")

    tags: dict[str, Tag] = {}
    for tag_index, raw_tag in enumerate(raw_tags):
        tag = _parse_tag(raw_tag, where, tag_index)
        if tag.name in tags:
            raise ConfigError(f"{where}: duplicate tag name {tag.name!r}")
        tags[tag.name] = tag

    unit = Unit(id=unit_id, name=name, tags=tags, sizes=sizes)
    _check_capacity(unit, where)
    return unit


def _parse_tag(raw: Any, where: str, index: int) -> Tag:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: tags[{index}] must be an object")
    for key in ("name", "address"):
        if key not in raw:
            raise ConfigError(f"{where}: tags[{index}] is missing {key!r}")
    label = raw.get("name")
    area = normalise_area(raw.get("area", "holding"))
    try:
        address = int(raw["address"])
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where}: tag {label!r} has a non-integer address") from exc

    kind = str(raw.get("type", "bool" if area in ("coil", "discrete") else "uint16")).lower()
    writable = raw.get("writable")
    if writable is None:
        writable = area in ("coil", "holding")
    if not isinstance(writable, bool):
        raise ConfigError(f"{where}: tag {label!r} 'writable' must be true or false")
    if writable and area in ("discrete", "input"):
        raise ConfigError(f"{where}: tag {label!r} is in read-only area {area!r} but marked writable")

    try:
        return Tag(
            name=label,
            area=area,
            address=address,
            type=kind,
            scale=float(raw.get("scale", 1.0)),
            offset=float(raw.get("offset", 0.0)),
            unit=str(raw.get("unit", "")),
            description=str(raw.get("description", "")),
            writable=writable,
            minimum=None if raw.get("min") is None else float(raw["min"]),
            maximum=None if raw.get("max") is None else float(raw["max"]),
            word_order=str(raw.get("word_order", "big")).lower(),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where}: tag {label!r} is invalid: {exc}") from exc


def _check_capacity(unit: Unit, where: str) -> None:
    for area in ("coil", "discrete", "holding", "input"):
        needed = max((tag.end_address + 1 for tag in unit.tags.values() if tag.area == area), default=0)
        size = unit.sizes.get(area, DEFAULT_AREA_SIZE)
        if needed > size:
            raise ConfigError(
                f"{where}: a tag in area {area!r} ends at address {needed - 1}, "
                f"but the area is only {size} words wide; raise sizes.{area}"
            )


def _require_str(document: dict, key: str, source: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{source}: {key!r} must be a non-empty string")
    return value.strip()


def build_stores(device: DeviceConfig) -> dict[int, Any]:
    """Create one :class:`DataStore` per unit, sized to hold every tag."""
    from .modbus.datastore import AREAS, DataStore

    stores = {}
    for unit_id, unit in device.units.items():
        sizes = {}
        for area in AREAS:
            needed = max(
                (tag.end_address + 1 for tag in unit.tags.values() if tag.area == area), default=0
            )
            sizes[area] = max(unit.sizes.get(area, DEFAULT_AREA_SIZE), needed)
        stores[unit_id] = DataStore(sizes=sizes)
    return stores


__all__ = ["DEFAULT_AREA_SIZE", "build_stores", "load_map", "parse_device"]
