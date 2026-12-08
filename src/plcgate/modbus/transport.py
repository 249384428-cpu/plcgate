"""Transports: Modbus TCP, RTU-over-TCP, and optional serial.

The transports speak raw PDUs. They own the socket or serial port, the
transaction ids, the timeouts and the framing, and nothing else.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from typing import Protocol, runtime_checkable

from ..errors import TransportError
from . import mbap, rtu


@runtime_checkable
class Transport(Protocol):
    def request(self, unit: int, pdu: bytes) -> bytes: ...

    def close(self) -> None: ...


class SocketTransport:
    """A TCP transport with pluggable framing (MBAP for Modbus TCP, RTU otherwise)."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 502,
        timeout: float = 2.0,
        framing: str = "mbap",
    ) -> None:
        if framing not in ("mbap", "rtu"):
            raise ValueError("framing must be 'mbap' or 'rtu'")
        self.host = host
        self.port = port
        self.timeout = timeout
        self.framing = framing
        self._sock: socket.socket | None = None
        self._tid = 0
        self._lock = threading.Lock()
        self._decoder = mbap.FrameDecoder() if framing == "mbap" else rtu.RtuDecoder(role="response")
        self.requests = 0
        self.timeouts = 0
        self.reconnects = 0

    # -- connection management -------------------------------------------------
    def connect(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise TransportError(f"cannot connect to {self.host}:{self.port}: {exc}") from exc
        sock.settimeout(self.timeout)
        self._sock = sock

    def _drop(self) -> None:
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None

    def close(self) -> None:
        with self._lock:
            self._drop()

    def __enter__(self) -> SocketTransport:
        self.connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- requests --------------------------------------------------------------
    def request(self, unit: int, pdu: bytes) -> bytes:
        with self._lock:
            return self._request_locked(unit, pdu)

    def _request_locked(self, unit: int, pdu: bytes) -> bytes:
        self.connect()
        assert self._sock is not None
        self.requests += 1
        if self.framing == "mbap":
            self._tid = (self._tid + 1) & 0xFFFF
            payload = mbap.pack(self._tid, unit, pdu)
            expected_tid = self._tid
        else:
            payload = rtu.frame(unit, pdu)
            expected_tid = None
        try:
            self._sock.sendall(payload)
            return self._read_response(unit, expected_tid)
        except TimeoutError as exc:
            self.timeouts += 1
            # A late answer would desynchronise the next request, so the socket
            # is closed and re-opened instead of being reused.
            self._drop()
            raise TransportError(f"timed out after {self.timeout}s waiting for unit {unit}") from exc
        except OSError as exc:
            self._drop()
            raise TransportError(f"link error talking to unit {unit}: {exc}") from exc

    def _read_response(self, unit: int, expected_tid: int | None) -> bytes:
        assert self._sock is not None
        self._sock.settimeout(self.timeout)
        deadline = time.monotonic() + self.timeout
        while True:
            if self.framing == "mbap":
                frames = self._decoder.feed(self._recv_some(deadline))
                for tid, frame_unit, frame_pdu in frames:
                    if tid != expected_tid or frame_unit != unit:
                        continue
                    return frame_pdu
            else:
                assert isinstance(self._decoder, rtu.RtuDecoder)
                frames = self._decoder.feed(self._recv_some(deadline))
                for frame_unit, frame_pdu in frames:
                    if frame_unit == unit:
                        return frame_pdu

    def _recv_some(self, deadline: float) -> bytes:
        assert self._sock is not None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("response deadline exceeded")
        self._sock.settimeout(remaining)
        chunk = self._sock.recv(4096)
        if not chunk:
            raise TransportError("peer closed the connection")
        return chunk


class TcpTransport(SocketTransport):
    def __init__(self, host: str = "127.0.0.1", port: int = 502, timeout: float = 2.0) -> None:
        super().__init__(host, port, timeout, framing="mbap")


class RtuTcpTransport(SocketTransport):
    """Modbus RTU carried over a TCP stream (serial device servers, ser2net)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 4000, timeout: float = 2.0) -> None:
        super().__init__(host, port, timeout, framing="rtu")


class SerialTransport:
    """Modbus RTU over a real serial line. Requires the ``serial`` extra."""

    def __init__(self, port: str, baudrate: int = 9600, timeout: float = 1.0, **kwargs: object) -> None:
        try:
            import serial  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise TransportError(
                "serial support needs pyserial: pip install 'plcgate[serial]'"
            ) from exc
        self._serial = serial.Serial(port=port, baudrate=baudrate, timeout=timeout, **kwargs)
        self._decoder = rtu.RtuDecoder(role="response")
        self.timeout = timeout
        self._lock = threading.Lock()

    def request(self, unit: int, pdu: bytes) -> bytes:
        with self._lock:
            self._serial.reset_input_buffer()
            self._serial.write(rtu.frame(unit, pdu))
            self._serial.flush()
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                chunk = self._serial.read(256)
                if not chunk:
                    continue
                for frame_unit, frame_pdu in self._decoder.feed(chunk):
                    if frame_unit == unit:
                        return frame_pdu
            raise TransportError(f"timed out after {self.timeout}s waiting for unit {unit}")

    def close(self) -> None:
        self._serial.close()


class MemoryTransport:
    """In-process transport used by tests and by ``--simulate``.

    ``handler`` receives (unit, pdu) and returns the response PDU, which keeps
    the policy and MCP layers identical whether they face a socket or not.
    """

    def __init__(self, handler, latency: float = 0.0) -> None:
        self._handler = handler
        self.latency = latency
        self.requests = 0
        self.closed = False

    def request(self, unit: int, pdu: bytes) -> bytes:
        self.requests += 1
        if self.closed:
            raise TransportError("transport is closed")
        if self.latency:
            time.sleep(self.latency)
        return self._handler(unit, pdu)

    def close(self) -> None:
        self.closed = True


def transport_from_url(url: str, timeout: float = 2.0) -> Transport:
    """Build a transport from ``tcp://host:port``, ``rtu://host:port`` or ``serial://COM3?baud=9600``."""
    if "://" not in url:
        raise TransportError(f"target must look like tcp://host:port, got {url!r}")
    scheme, rest = url.split("://", 1)
    scheme = scheme.lower()
    try:
        if scheme in ("tcp", "modbus", "modbus-tcp"):
            host, port = _split_host_port(rest, 502)
            return TcpTransport(host, port, timeout)
        if scheme in ("rtu", "rtu-tcp"):
            host, port = _split_host_port(rest, 4000)
            return RtuTcpTransport(host, port, timeout)
    except ValueError as exc:
        raise TransportError(f"malformed target {url!r}: {exc}") from exc
    if scheme == "serial":
        port, _, query = rest.partition("?")
        baud = 9600
        for part in query.split("&"):
            key, _, value = part.partition("=")
            if key.strip() in ("baud", "baudrate") and value.strip().isdigit():
                baud = int(value)
        return SerialTransport(port, baud, timeout)
    raise TransportError(f"unsupported scheme {scheme!r} in target {url!r}")


def _split_host_port(rest: str, default_port: int) -> tuple[str, int]:
    rest = rest.strip("/")
    if not rest:
        return "127.0.0.1", default_port
    if rest.startswith("["):  # IPv6
        host, _, tail = rest[1:].partition("]")
        tail = tail.lstrip(":")
        return host, int(tail) if tail else default_port
    if ":" in rest:
        host, _, port = rest.rpartition(":")
        return host or "127.0.0.1", int(port)
    return rest, default_port
