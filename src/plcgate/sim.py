"""Signal generation so the simulator looks like a running plant.

A register that never changes makes an agent look smart when it is not. These
patterns give input registers a believable sine, triangle or random walk, so
readings move while the agent is watching.
"""

from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass, field

from .modbus.datastore import DataStore
from .model import DeviceConfig

KINDS = ("sine", "triangle", "square", "sawtooth", "random_walk")


@dataclass
class Pattern:
    area: str
    address: int
    kind: str = "sine"
    minimum: int = 0
    maximum: int = 1000
    period_s: float = 60.0
    phase: float = 0.0
    step: int = 25
    unit: int = 1
    _value: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"pattern kind must be one of {', '.join(KINDS)}")
        if self.period_s <= 0:
            raise ValueError("pattern period_s must be > 0")
        if self.area not in ("holding", "input"):
            raise ValueError("patterns can only drive holding or input registers")
        self._value = float((self.minimum + self.maximum) / 2)

    def sample(self, elapsed: float, rng: random.Random) -> int:
        span = self.maximum - self.minimum
        phase = (elapsed / self.period_s + self.phase) % 1.0
        if self.kind == "sine":
            normalised = 0.5 + 0.5 * math.sin(phase * 2 * math.pi)
        elif self.kind == "triangle":
            normalised = 2 * phase if phase < 0.5 else 2 * (1 - phase)
        elif self.kind == "square":
            normalised = 1.0 if phase < 0.5 else 0.0
        elif self.kind == "sawtooth":
            normalised = phase
        else:  # random_walk
            self._value += rng.uniform(-self.step, self.step)
            self._value = min(float(self.maximum), max(float(self.minimum), self._value))
            return int(round(self._value))
        return int(round(self.minimum + normalised * span))


class PatternEngine:
    """Updates registers from patterns on a background thread."""

    def __init__(
        self,
        stores: dict[int, DataStore],
        patterns: list[Pattern],
        interval: float = 0.5,
        seed: int = 0,
    ) -> None:
        self.stores = stores
        self.patterns = patterns
        self.interval = interval
        self._rng = random.Random(seed)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = time.monotonic()
        self.updates = 0

    def start(self) -> None:
        if not self.patterns:
            return
        self._thread = threading.Thread(target=self._loop, name="plcgate-patterns", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.step()

    def step(self, elapsed: float | None = None) -> None:
        now = elapsed if elapsed is not None else time.monotonic() - self._started
        for pattern in self.patterns:
            store = self.stores.get(pattern.unit)
            if store is None:
                continue
            store.set_register(pattern.area, pattern.address, pattern.sample(now, self._rng))
            self.updates += 1


def patterns_from_device(device: DeviceConfig) -> tuple[list[Pattern], float]:
    """Read the optional ``simulation`` block of a register map."""
    block = device.simulation or {}
    if not isinstance(block, dict):
        raise ValueError("simulation must be an object")
    interval = float(block.get("interval_ms", 500)) / 1000.0
    patterns: list[Pattern] = []
    for index, raw in enumerate(block.get("patterns", [])):
        if not isinstance(raw, dict):
            raise ValueError(f"simulation.patterns[{index}] must be an object")
        patterns.append(
            Pattern(
                area=str(raw.get("area", "input")),
                address=int(raw["address"]),
                kind=str(raw.get("kind", "sine")),
                minimum=int(raw.get("min", 0)),
                maximum=int(raw.get("max", 1000)),
                period_s=float(raw.get("period_s", 60.0)),
                phase=float(raw.get("phase", 0.0)),
                step=int(raw.get("step", 25)),
                unit=int(raw.get("unit", min(device.units))),
            )
        )
    return patterns, interval


__all__ = ["KINDS", "Pattern", "PatternEngine", "patterns_from_device"]
