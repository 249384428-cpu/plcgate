from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.config import build_stores, load_map, parse_device  # noqa: E402
from plcgate.errors import ConfigError  # noqa: E402
from plcgate.model import DeviceConfig, Tag  # noqa: E402


class TagTests(unittest.TestCase):
    def test_uint16_scaling(self) -> None:
        tag = Tag("level", "holding", 100, "uint16", scale=0.01, unit="m")
        self.assertEqual(tag.decode([420]), 4.2)
        self.assertEqual(tag.encode(4.2), [420])
        self.assertEqual(tag.end_address, 100)

    def test_int16_negative(self) -> None:
        tag = Tag("temp", "input", 0, "int16", scale=0.1)
        self.assertEqual(tag.decode([0xFF9C]), -10.0)
        self.assertEqual(tag.encode(-10.0), [0xFF9C])

    def test_uint32_word_order(self) -> None:
        big = Tag("volume", "input", 0, "uint32")
        self.assertEqual(big.decode([0x0001, 0x0002]), 0x00010002)
        self.assertEqual(big.encode(0x00010002), [1, 2])
        little = Tag("volume", "input", 0, "uint32", word_order="little")
        self.assertEqual(little.decode([2, 1]), 0x00010002)
        self.assertEqual(little.encode(0x00010002), [2, 1])

    def test_int32_negative(self) -> None:
        tag = Tag("delta", "input", 0, "int32")
        self.assertEqual(tag.decode([0xFFFF, 0xFFFE]), -2)
        self.assertEqual(tag.encode(-2), [0xFFFF, 0xFFFE])

    def test_float32(self) -> None:
        tag = Tag("pressure", "input", 5, "float32")
        words = tag.encode(2.5)
        self.assertEqual(tag.decode(words), 2.5)
        self.assertAlmostEqual(tag.decode(tag.encode(-18.125)), -18.125)

    def test_bool(self) -> None:
        tag = Tag("pump", "coil", 0, "bool", writable=True)
        self.assertTrue(tag.decode([1]))
        self.assertEqual(tag.encode(True), [1])
        self.assertEqual(tag.encode("off"), [0])

    def test_limits(self) -> None:
        tag = Tag("setpoint", "holding", 0, "uint16", scale=0.01, minimum=0.5, maximum=6.0)
        with self.assertRaises(ConfigError):
            tag.encode(9.0)
        with self.assertRaises(ConfigError):
            tag.encode(0.1)

    def test_not_representable(self) -> None:
        tag = Tag("setpoint", "holding", 0, "uint16", scale=0.5)
        with self.assertRaises(ConfigError):
            tag.encode(1.2)

    def test_invalid_definitions(self) -> None:
        with self.assertRaises(ConfigError):
            Tag("bad name!", "holding", 0)
        with self.assertRaises(ConfigError):
            Tag("x", "holding", 70000)
        with self.assertRaises(ConfigError):
            Tag("x", "coil", 0, "uint16")
        with self.assertRaises(ConfigError):
            Tag("x", "holding", 0, "bool")
        with self.assertRaises(ConfigError):
            Tag("x", "holding", 0, scale=0)
        with self.assertRaises(ConfigError):
            Tag("x", "discrete", 0, writable=True)


def demo_document() -> dict:
    return {
        "id": "demo",
        "name": "Demo",
        "units": [
            {
                "id": 1,
                "name": "PLC 1",
                "tags": [
                    {"name": "pump", "area": "coil", "address": 0},
                    {"name": "level", "area": "holding", "address": 100, "scale": 0.01},
                ],
            },
            {
                "id": 2,
                "name": "PLC 2",
                "tags": [
                    {"name": "pump", "area": "coil", "address": 0},
                    {"name": "flow", "area": "input", "address": 1, "type": "uint16"},
                ],
            },
        ],
    }


class ConfigTests(unittest.TestCase):
    def test_parse_device(self) -> None:
        device = parse_device(demo_document())
        self.assertEqual(device.id, "demo")
        self.assertEqual(sorted(device.units), [1, 2])
        self.assertEqual(device.tag_count, 4)
        self.assertTrue(device.find("pump", 1)[1].writable)
        self.assertFalse(device.find("flow")[1].writable)

    def test_ambiguous_tag(self) -> None:
        device = parse_device(demo_document())
        with self.assertRaises(ConfigError) as ctx:
            device.find("pump")
        self.assertIn("several units", str(ctx.exception))

    def test_unknown_unit(self) -> None:
        device = parse_device(demo_document())
        with self.assertRaises(ConfigError):
            device.unit(9)

    def test_duplicate_tag(self) -> None:
        document = demo_document()
        document["units"][0]["tags"].append({"name": "pump", "area": "coil", "address": 4})
        with self.assertRaises(ConfigError):
            parse_device(document)

    def test_capacity_error(self) -> None:
        document = demo_document()
        document["units"][0]["sizes"] = {"holding": 50}
        with self.assertRaises(ConfigError) as ctx:
            parse_device(document)
        self.assertIn("sizes.holding", str(ctx.exception))

    def test_missing_fields(self) -> None:
        for document in ({}, {"id": "x"}, {"id": "x", "units": []}):
            with self.subTest(document=document), self.assertRaises(ConfigError):
                parse_device(document)

    def test_writable_read_only_area(self) -> None:
        document = demo_document()
        document["units"][0]["tags"].append(
            {"name": "bad", "area": "input", "address": 8, "writable": True}
        )
        with self.assertRaises(ConfigError):
            parse_device(document)

    def test_load_json_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "map.json"
            path.write_text(json.dumps(demo_document()), encoding="utf-8")
            device = load_map(path)
            self.assertEqual(device.tag_count, 4)

    def test_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "map.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_map(path)

    def test_missing_file(self) -> None:
        with self.assertRaises(ConfigError):
            load_map("does-not-exist.json")

    def test_yaml_without_pyyaml(self) -> None:
        try:
            import yaml  # noqa: F401
        except ImportError:
            with tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / "map.yaml"
                path.write_text("id: x\n", encoding="utf-8")
                with self.assertRaises(ConfigError) as ctx:
                    load_map(path)
                self.assertIn("PyYAML", str(ctx.exception))
        else:
            self.skipTest("PyYAML is installed in this environment")

    def test_build_stores_sizes(self) -> None:
        device: DeviceConfig = parse_device(demo_document())
        stores = build_stores(device)
        self.assertEqual(sorted(stores), [1, 2])
        self.assertGreaterEqual(stores[1].sizes["holding"], 101)
        self.assertGreaterEqual(stores[1].sizes["coil"], 1)


if __name__ == "__main__":
    unittest.main()
