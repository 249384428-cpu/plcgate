"""A threaded Modbus TCP / RTU-over-TCP server for simulation and CI."""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from dataclasses import dataclass, field

from .errors import GATEWAY_TARGET_FAILED, ILLEGAL_FUNCTION
from .faults import FaultInjector
from .modbus import mbap, rtu
from .modbus import pdu as pdu_mod
from .modbus.datastore import DataStore

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5020


@dataclass
class ServerStats:
    requests: int = 0
    exceptions: int = 0
    faults: int = 0
    connections: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    per_unit: dict[int, int] = field(default_factory=dict)
    per_function: dict[int, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, unit: int, function: int, bytes_in: int, bytes_out: int, exception: bool) -> None:
        with self._lock:
            self.requests += 1
            self.bytes_in += bytes_in
            self.bytes_out += bytes_out
            self.exceptions += int(exception)
            self.per_unit[unit] = self.per_unit.get(unit, 0) + 1
            self.per_function[function] = self.per_function.get(function, 0) + 1

    def record_fault(self) -> None:
        with self._lock:
            self.faults += 1

    def record_connection(self) -> None:
        with self._lock:
            self.connections += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "requests": self.requests,
                "exceptions": self.exceptions,
                "faults": self.faults,
                "connections": self.connections,
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "per_unit": dict(sorted(self.per_unit.items())),
                "per_function": {
                    pdu_mod.function_name(fc): count
                    for fc, count in sorted(self.per_function.items())
                },
            }


class ModbusServer:
    """Serve one or more units on TCP.

    ``framing="mbap"`` speaks Modbus TCP, ``framing="rtu"`` speaks RTU frames
    over the same TCP stream, which is what serial device servers expose.
    """

    def __init__(
        self,
        units: dict[int, DataStore],
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        framing: str = "mbap",
        faults: FaultInjector | None = None,
        name: str = "plcgate",
    ) -> None:
        if not units:
            raise ValueError("a server needs at least one unit")
        if framing not in ("mbap", "rtu"):
            raise ValueError("framing must be 'mbap' or 'rtu'")
        self.units = units
        self.host = host
        self.requested_port = port
        self.framing = framing
        self.faults = faults
        self.name = name
        self.stats = ServerStats()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._stop = threading.Event()
        self._bound_port = port

    # -- lifecycle -------------------------------------------------------------
    @property
    def port(self) -> int:
        return self._bound_port

    def start(self, timeout: float = 5.0) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.requested_port))
        sock.listen(64)
        sock.settimeout(0.2)
        self._sock = sock
        self._bound_port = sock.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, name=f"{self.name}-accept", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._thread.is_alive():
            time.sleep(0.01)
        return self._bound_port

    def serve_forever(self) -> None:
        if self._sock is None:
            self.start()
        assert self._thread is not None
        try:
            self._thread.join()
        except KeyboardInterrupt:  # pragma: no cover - interactive use
            self.stop()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            with contextlib.suppress(OSError):
                client.close()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def __enter__(self) -> ModbusServer:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- request handling ------------------------------------------------------
    def handle_pdu(self, unit: int, pdu: bytes) -> bytes:
        """Dispatch one PDU without any transport, used by tests and by --simulate."""
        function = pdu[0] if pdu else 0
        store = self.units.get(unit)
        if store is None:
            return pdu_mod.build_exception(function or ILLEGAL_FUNCTION, GATEWAY_TARGET_FAILED)
        if not pdu:
            return pdu_mod.build_exception(ILLEGAL_FUNCTION, ILLEGAL_FUNCTION)
        response = store.execute(pdu)
        if self.faults is not None:
            outcome = self.faults.apply(unit, function, response)
            if outcome.action is not None:
                self.stats.record_fault()
            if outcome.delay:
                time.sleep(outcome.delay)
            if outcome.pdu is None:
                raise FaultRecorded()
            response = outcome.pdu
        return response

    def _dispatch(self, unit: int, pdu: bytes) -> bytes | None:
        """Like :meth:`handle_pdu` but turns a dropped response into ``None``."""
        try:
            return self.handle_pdu(unit, pdu)
        except FaultRecorded:
            return None

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.stats.record_connection()
            with self._clients_lock:
                self._clients.add(conn)
            threading.Thread(
                target=self._client_loop, args=(conn,), name=f"{self.name}-client", daemon=True
            ).start()

    def _client_loop(self, conn: socket.socket) -> None:
        decoder = (
            mbap.FrameDecoder() if self.framing == "mbap" else rtu.RtuDecoder(role="request")
        )
        conn.settimeout(30.0)
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                for frame in decoder.feed(chunk):
                    if self.framing == "mbap":
                        tid, unit, request_pdu = frame
                    else:
                        unit, request_pdu = frame
                        tid = 0
                    response = self._dispatch(unit, request_pdu)
                    function = request_pdu[0] if request_pdu else 0
                    if response is None:
                        self.stats.record(unit, function, len(chunk), 0, exception=False)
                        continue
                    wire = (
                        mbap.pack(tid, unit, response)
                        if self.framing == "mbap"
                        else rtu.frame(unit, response)
                    )
                    conn.sendall(wire)
                    self.stats.record(
                        unit,
                        function,
                        len(chunk),
                        len(wire),
                        exception=bool(response and response[0] & 0x80),
                    )
        except OSError:
            pass
        finally:
            with self._clients_lock:
                self._clients.discard(conn)
            with contextlib.suppress(OSError):
                conn.close()


class FaultRecorded(Exception):
    """Internal signal: the injector decided to drop this response."""
