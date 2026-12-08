"""Tamper-evident audit log: JSON Lines with a SHA-256 hash chain.

Every entry carries the hash of the previous one. Removing a line, editing a
value or reordering entries breaks the chain, and ``plcgate audit verify``
reports the first broken sequence number. That is the difference between a log
and evidence that nothing was quietly rewritten after the fact.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS_HASH = "0" * 64


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def entry_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    digest = hashlib.sha256()
    digest.update(prev_hash.encode("ascii"))
    digest.update(b"\n")
    digest.update(_canonical(payload))
    return digest.hexdigest()


@dataclass(frozen=True)
class VerifyReport:
    ok: bool
    entries: int
    broken_at: int | None
    message: str
    last_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "entries": self.entries,
            "broken_at": self.broken_at,
            "message": self.message,
            "last_hash": self.last_hash,
        }


class AuditLog:
    """Append-only audit log with one writer per process."""

    def __init__(self, path: str | Path, fsync: bool = False) -> None:
        self.path = Path(path)
        self.fsync = fsync
        self._lock = threading.Lock()
        self._seq = 0
        self._last_hash = GENESIS_HASH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._resume()

    def _resume(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._seq = max(self._seq, int(record.get("seq", 0)))
                self._last_hash = str(record.get("hash", self._last_hash))

    @property
    def last_hash(self) -> str:
        return self._last_hash

    @property
    def seq(self) -> int:
        return self._seq

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            seq = self._seq + 1
            payload: dict[str, Any] = dict(event)
            payload.pop("hash", None)
            payload.pop("prev_hash", None)
            record = dict(payload)
            record["seq"] = seq
            record["ts"] = payload.get("ts") or _now_iso()
            record["prev_hash"] = self._last_hash
            record["hash"] = entry_hash(self._last_hash, record)
            line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                if self.fsync:
                    import os

                    os.fsync(handle.fileno())
            self._seq = seq
            self._last_hash = record["hash"]
            return record

    # -- reading ---------------------------------------------------------------
    def read(self) -> Iterator[dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue

    def entries(self) -> list[dict[str, Any]]:
        return list(self.read())

    def tail(self, count: int = 10) -> list[dict[str, Any]]:
        return self.entries()[-count:]

    def __len__(self) -> int:
        return sum(1 for _ in self.read())

    # -- verification ----------------------------------------------------------
    @staticmethod
    def verify(path: str | Path) -> VerifyReport:
        path = Path(path)
        if not path.exists():
            return VerifyReport(True, 0, None, "no audit entries yet")
        prev = GENESIS_HASH
        expected_seq = 1
        count = 0
        with path.open("r", encoding="utf-8-sig") as handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    return VerifyReport(
                        False, count, expected_seq, f"line {line_number} is not valid JSON: {exc}"
                    )
                count += 1
                seq = record.get("seq")
                if seq != expected_seq:
                    return VerifyReport(
                        False,
                        count,
                        expected_seq,
                        f"line {line_number}: expected seq {expected_seq}, found {seq!r}",
                    )
                if record.get("prev_hash") != prev:
                    return VerifyReport(
                        False, count, seq, f"entry {seq}: prev_hash does not match the previous entry"
                    )
                stored = record.get("hash")
                body = {key: value for key, value in record.items() if key != "hash"}
                recomputed = entry_hash(str(record.get("prev_hash")), body)
                if recomputed != stored:
                    return VerifyReport(False, count, seq, f"entry {seq}: hash mismatch, content changed")
                prev = str(stored)
                expected_seq += 1
        return VerifyReport(True, count, None, f"{count} entries verified", last_hash=prev)


__all__ = ["AuditLog", "GENESIS_HASH", "VerifyReport", "entry_hash"]
