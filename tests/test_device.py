from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.config import parse_device  # noqa: E402
from plcgate.device import TagDevice, plan_blocks  # noqa: E402
from plcgate.errors import ConfigError  # noqa: E402
from plcgate.model import DeviceConfig  # noqa: E402

DOCUMENT = {
    "id": "bench",
    "name": "Bench rig",
    "units": [
        {
            "id": 1,
            "name": "Rig",
            "tags": [
                {"name": "run", "area": "coil", "address": 0},
                {"name": "level", "area": "holding", "address": 100, "scale": 0.01, "unit": "m"},
                {"name": "flow", "area": "holding", "address": 101, "scale": 0.1, "unit": "m3/h"},
                {"name": "speed", "area": "holding", "address": 102},
                {"name": "far", "area": "holding", "address": 200},
                {"name": "pressure", "area": "input", "address": 5, "type": "float32", "unit": "bar"},
                {"name": "volume", "area": "input", "address": 7, "type": "uint32"},
            ],
        }
    ],
}


def bench_device() -> TagDevice:
    return TagDevice.local(parse_device(DOCUMENT))


class TagDeviceTests(unittest.TestCase):
    def test_read_all_tags(self) -> None:
        device = bench_device()
        readings, errors = device.read_many(None)
        self.assertEqual(errors, [])
        self.assertEqual(len(readings), 7)
        self.assertEqual({reading.tag for reading in readings}, {tag.name for tag in DEVICE_TAGS})
        level = next(reading for reading in readings if reading.tag == "level")
        self.assertEqual(level.value, 0.0)
        self.assertEqual(level.area, "holding")
        self.assertEqual(level.engineering_unit, "m")

    def test_contiguous_tags_share_one_request(self) -> None:
        device = bench_device()
        calls: list[tuple[str, int, int]] = []
        original = device.io.read

        def counting(unit, area, address, count):
            calls.append((area, address, count))
            return original(unit, area, address, count)

        device.io.read = counting  # type: ignore[method-assign]
        device.read_many(["level", "flow", "speed"])
        self.assertEqual(calls, [("holding", 100, 3)])

    def test_gap_splits_requests(self) -> None:
        device = bench_device()
        calls: list[tuple[str, int, int]] = []
        original = device.io.read

        def counting(unit, area, address, count):
            calls.append((area, address, count))
            return original(unit, area, address, count)

        device.io.read = counting  # type: ignore[method-assign]
        device.read_many(["level", "far"])
        self.assertEqual(calls, [("holding", 100, 1), ("holding", 200, 1)])

    def test_write_roundtrip(self) -> None:
        device = bench_device()
        result = device.write_tag("level", 4.2)
        self.assertEqual(result.before, 0.0)
        self.assertEqual(result.after, 4.2)
        self.assertTrue(result.verified)
        self.assertEqual(result.words, (420,))
        self.assertEqual(device.read_tag("level").value, 4.2)

    def test_write_coil(self) -> None:
        device = bench_device()
        result = device.write_tag("run", True)
        self.assertTrue(result.after)
        self.assertTrue(device.read_tag("run").value)

    def test_read_only_tag(self) -> None:
        device = bench_device()
        with self.assertRaises(ConfigError):
            device.write_tag("pressure", 1.0)

    def test_unknown_tag(self) -> None:
        device = bench_device()
        with self.assertRaises(ConfigError):
            device.read_tag("nope")

    def test_float_and_uint32(self) -> None:
        device = bench_device()
        store = device.stores[1]
        for offset, word in enumerate(DEVICE.find("pressure")[1].encode(2.5)):
            store.set_register("input", 5 + offset, word)
        self.assertEqual(device.read_tag("pressure").value, 2.5)
        store.set_register("input", 7, 0x0001)
        store.set_register("input", 8, 0x0002)
        self.assertEqual(device.read_tag("volume").value, 0x00010002)

    def test_read_area(self) -> None:
        device = bench_device()
        self.assertEqual(device.read_area("holding", 100, 3), [0, 0, 0])

    def test_map_document(self) -> None:
        document = bench_device().map_document()
        self.assertEqual(document["device"], "bench")
        self.assertEqual(len(document["units"]), 1)
        names = [tag["name"] for tag in document["units"][0]["tags"]]
        self.assertIn("level", names)
        level = next(tag for tag in document["units"][0]["tags"] if tag["name"] == "level")
        self.assertEqual(level["scale"], 0.01)
        self.assertTrue(level["writable"])


class PlanBlocksTests(unittest.TestCase):
    def test_merges_and_splits(self) -> None:
        device = parse_device(DOCUMENT)
        unit = device.unit(1)
        tags = [unit.tag(name) for name in ("level", "flow", "speed", "far")]
        blocks = plan_blocks(tags)
        self.assertEqual(
            [(area, start, count) for area, start, count, _ in blocks],
            [("holding", 100, 3), ("holding", 200, 1)],
        )

    def test_register_limit(self) -> None:
        from plcgate.model import Tag

        tags = [Tag(f"t{index}", "holding", index) for index in range(300)]
        blocks = plan_blocks(tags, max_registers=125)
        self.assertEqual([count for _, _, count, _ in blocks], [125, 125, 50])

    def test_bit_areas_are_separate(self) -> None:
        from plcgate.model import Tag

        tags = [
            Tag("coil0", "coil", 0, type="bool"),
            Tag("reg0", "holding", 0),
            Tag("coil1", "coil", 1, type="bool"),
        ]
        blocks = plan_blocks(tags)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0][0], "coil")
        self.assertEqual(blocks[1][0], "holding")


DEVICE: DeviceConfig = parse_device(DOCUMENT)
DEVICE_TAGS = [tag for unit in DEVICE.units.values() for tag in unit.tags.values()]


if __name__ == "__main__":
    unittest.main()
