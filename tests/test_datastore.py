from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from plcgate.errors import ILLEGAL_DATA_ADDRESS, ProtocolError  # noqa: E402
from plcgate.modbus.datastore import DataStore  # noqa: E402


def small_store() -> DataStore:
    return DataStore(sizes={"coil": 16, "discrete": 16, "holding": 16, "input": 16})


class DataStoreTests(unittest.TestCase):
    def test_defaults_are_zero(self) -> None:
        store = small_store()
        self.assertEqual(store.read_registers("holding", 0, 4), [0, 0, 0, 0])
        self.assertEqual(store.read_bits("coil", 0, 4), [0, 0, 0, 0])

    def test_write_and_read(self) -> None:
        store = small_store()
        store.write_registers("holding", 2, [7, 8])
        self.assertEqual(store.read_registers("holding", 2, 2), [7, 8])
        store.write_bits("coil", 3, [1, 0, 1])
        self.assertEqual(store.read_bits("coil", 3, 3), [1, 0, 1])

    def test_range_errors(self) -> None:
        store = small_store()
        with self.assertRaises(ProtocolError) as ctx:
            store.read_registers("holding", 15, 2)
        self.assertEqual(ctx.exception.code, ILLEGAL_DATA_ADDRESS)
        with self.assertRaises(ProtocolError):
            store.read_registers("holding", -1, 1)
        with self.assertRaises(ProtocolError):
            store.read_registers("holding", 0, 0)

    def test_read_only_areas(self) -> None:
        store = small_store()
        with self.assertRaises(ProtocolError):
            store.write_registers("input", 0, [1])
        with self.assertRaises(ProtocolError):
            store.write_bits("discrete", 0, [1])
        store.set_register("input", 0, 9)
        self.assertEqual(store.read_registers("input", 0, 1), [9])
        store.set_bits("discrete", 0, [1])
        self.assertEqual(store.read_bits("discrete", 0, 1), [1])

    def test_snapshot_restore(self) -> None:
        store = small_store()
        store.write_registers("holding", 0, [1, 2])
        snapshot = store.snapshot()
        store.write_registers("holding", 0, [9, 9])
        store.restore(snapshot)
        self.assertEqual(store.read_registers("holding", 0, 2), [1, 2])

    def test_execute_read(self) -> None:
        store = small_store()
        store.write_registers("holding", 0, [0x1234, 0x5678])
        response = store.execute(bytes.fromhex("0300000002"))
        self.assertEqual(response.hex(), "030412345678")

    def test_execute_write_single(self) -> None:
        store = small_store()
        response = store.execute(bytes.fromhex("050000FF00"))
        self.assertEqual(response.hex(), "050000ff00")
        self.assertEqual(store.read_bits("coil", 0, 1), [1])

    def test_execute_write_multiple(self) -> None:
        store = small_store()
        response = store.execute(bytes.fromhex("10000000020400010002"))
        self.assertEqual(response.hex(), "1000000002")
        self.assertEqual(store.read_registers("holding", 0, 2), [1, 2])

    def test_execute_illegal_function(self) -> None:
        store = small_store()
        self.assertEqual(store.execute(bytes.fromhex("4100000001")).hex(), "c101")

    def test_execute_illegal_address(self) -> None:
        store = small_store()
        self.assertEqual(store.execute(bytes.fromhex("030F000002")).hex(), "8302")

    def test_execute_ignores_empty_pdu(self) -> None:
        store = small_store()
        response = store.execute(b"")
        self.assertEqual(len(response), 2)
        self.assertEqual(response[1], 0x01)


if __name__ == "__main__":
    unittest.main()
