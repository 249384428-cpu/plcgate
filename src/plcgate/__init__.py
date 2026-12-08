"""plcgate - a safety gate between AI agents and industrial Modbus devices.

The package is deliberately dependency free at runtime: the Modbus stack, the
policy engine, the audit log and the MCP transport are implemented on top of
the Python standard library only. That matters in plant networks where pip is
not allowed to reach the internet.
"""

from __future__ import annotations

__version__ = "0.1.0"
__all__ = ["__version__"]
