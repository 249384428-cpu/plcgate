from __future__ import annotations

import pathlib
import random
import sys
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.config import load_map, parse_device  # noqa: E402
from plcgate.modbus.datastore import DataStore  # noqa: E402
from plcgate.sim import Pattern, PatternEngine, patterns_from_device  # noqa: E402

EXAMPLES = pathlib.Path(__file__).resolve().parents[1] / "examples"
RNG = random.Random(1)

MINIMAL = {
    "id": "plain",
    "units": [{"id": 1, "tags": [{"name": "x", "area": "holding", "address": 0}]}],
}


class PatternTests(unittest.TestCase):
    def test_sine_stays_in_range(self) -> None:
        pattern = Pattern("input", 0, "sine", minimum=100, maximum=200, period_s=10)
        samples = [pattern.sample(index / 10, RNG) for index in range(100)]
        self.assertEqual(min(samples), 100)
        self.assertEqual(max(samples), 200)
        self.assertGreater(len(set(samples)), 30)

    def test_triangle(self) -> None:
        triangle = Pattern("input", 0, "triangle", 0, 100, period_s=4)
        self.assertEqual(triangle.sample(0, RNG), 0)
        self.assertEqual(triangle.sample(2, RNG), 100)
        self.assertEqual(triangle.sample(4, RNG), 0)

    def test_sawtooth(self) -> None:
        saw = Pattern("input", 1, "sawtooth", 0, 100, period_s=4)
        self.assertEqual(saw.sample(0, RNG), 0)
        self.assertGreater(saw.sample(3, RNG), 50)

    def test_square(self) -> None:
        square = Pattern("input", 0, "square", 10, 20, period_s=2)
        self.assertEqual(square.sample(0.1, RNG), 20)
        self.assertEqual(square.sample(1.1, RNG), 10)

    def test_random_walk_is_clamped(self) -> None:
        walk = Pattern("input", 0, "random_walk", 0, 100, step=30)
        rng = random.Random(3)
        samples = [walk.sample(0, rng) for _ in range(200)]
        self.assertGreaterEqual(min(samples), 0)
        self.assertLessEqual(max(samples), 100)
        self.assertGreater(len(set(samples)), 2)

    def test_invalid_patterns(self) -> None:
        with self.assertRaises(ValueError):
            Pattern("input", 0, "cosine")
        with self.assertRaises(ValueError):
            Pattern("input", 0, "sine", period_s=0)
        with self.assertRaises(ValueError):
            Pattern("coil", 0, "sine")

    def test_patterns_from_example_map(self) -> None:
        device = load_map(EXAMPLES / "water_plant.json")
        patterns, interval = patterns_from_device(device)
        self.assertEqual(len(patterns), 6)
        self.assertAlmostEqual(interval, 0.5)
        self.assertEqual({pattern.unit for pattern in patterns}, {1, 2})
        self.assertEqual(patterns[0].kind, "sine")

    def test_patterns_absent(self) -> None:
        patterns, interval = patterns_from_device(parse_device(MINIMAL))
        self.assertEqual(patterns, [])
        self.assertAlmostEqual(interval, 0.5)


class PatternEngineTests(unittest.TestCase):
    def test_step_writes_registers(self) -> None:
        store = DataStore()
        engine = PatternEngine({1: store}, [Pattern("input", 3, "sine", 0, 1000, period_s=10)])
        engine.step(0)
        first = store.read_registers("input", 3, 1)[0]
        engine.step(2.5)
        second = store.read_registers("input", 3, 1)[0]
        self.assertNotEqual(first, second)
        self.assertEqual(engine.updates, 2)

    def test_unknown_unit_is_ignored(self) -> None:
        store = DataStore()
        engine = PatternEngine({1: store}, [Pattern("input", 3, "sine", unit=9)])
        engine.step(1)
        self.assertEqual(store.read_registers("input", 3, 1), [0])

    def test_thread_start_and_stop(self) -> None:
        store = DataStore()
        engine = PatternEngine({1: store}, [Pattern("input", 0, "sine", 0, 100)], interval=0.01)
        engine.start()
        time.sleep(0.08)
        engine.stop()
        self.assertGreater(engine.updates, 0)
        self.assertIsNone(engine._thread)

    def test_start_without_patterns(self) -> None:
        engine = PatternEngine({}, [])
        engine.start()
        self.assertIsNone(engine._thread)


if __name__ == "__main__":
    unittest.main()
