"""Exception types shared across plcgate."""

from __future__ import annotations

# Modbus exception codes (Modbus Application Protocol V1.1b3, section 7).
ILLEGAL_FUNCTION = 0x01
ILLEGAL_DATA_ADDRESS = 0x02
ILLEGAL_DATA_VALUE = 0x03
SERVER_DEVICE_FAILURE = 0x04
ACKNOWLEDGE = 0x05
SERVER_DEVICE_BUSY = 0x06
MEMORY_PARITY_ERROR = 0x08
GATEWAY_PATH_UNAVAILABLE = 0x0A
GATEWAY_TARGET_FAILED = 0x0B

EXCEPTION_NAMES = {
    ILLEGAL_FUNCTION: "ILLEGAL_FUNCTION",
    ILLEGAL_DATA_ADDRESS: "ILLEGAL_DATA_ADDRESS",
    ILLEGAL_DATA_VALUE: "ILLEGAL_DATA_VALUE",
    SERVER_DEVICE_FAILURE: "SERVER_DEVICE_FAILURE",
    ACKNOWLEDGE: "ACKNOWLEDGE",
    SERVER_DEVICE_BUSY: "SERVER_DEVICE_BUSY",
    MEMORY_PARITY_ERROR: "MEMORY_PARITY_ERROR",
    GATEWAY_PATH_UNAVAILABLE: "GATEWAY_PATH_UNAVAILABLE",
    GATEWAY_TARGET_FAILED: "GATEWAY_TARGET_FAILED",
}


def exception_name(code: int) -> str:
    return EXCEPTION_NAMES.get(code, f"UNKNOWN_EXCEPTION_0x{code:02X}")


class PlcgateError(Exception):
    """Base class for every error raised by this package."""


class ConfigError(PlcgateError):
    """A register map, policy file or CLI argument is not usable."""


class TransportError(PlcgateError):
    """The TCP/serial link failed (refused, closed, timed out)."""


class ProtocolError(PlcgateError):
    """A frame violates the Modbus spec.

    ``code`` is the Modbus exception code that a server should answer with,
    or that a client received from a server.
    """

    def __init__(self, message: str, code: int = ILLEGAL_DATA_VALUE) -> None:
        super().__init__(message)
        self.code = code


class DeviceException(PlcgateError):
    """A device answered with a Modbus exception response."""

    def __init__(self, function: int, code: int, detail: str = "") -> None:
        self.function = function
        self.code = code
        self.detail = detail
        text = f"device rejected FC{function:02X} with {exception_name(code)} (0x{code:02X})"
        if detail:
            text = f"{text}: {detail}"
        super().__init__(text)


class PolicyDenied(PlcgateError):
    """The policy engine refused an operation."""

    def __init__(self, message: str, decision: object | None = None) -> None:
        super().__init__(message)
        self.decision = decision
