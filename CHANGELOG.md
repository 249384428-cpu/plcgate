# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-08

First public release.

### Added

- Modbus implementation: CRC-16/MODBUS, PDU codec for FC 01/02/03/04/05/06/15/16,
  MBAP framing with a stream decoder, RTU framing with CRC resynchronisation,
  TCP, RTU-over-TCP and optional serial transports.
- Typed client that validates every response against the request it sent.
- Threaded simulator with multiple units, sparse data stores, signal patterns
  and deterministic fault injection (drop, delay, exception, corrupt,
  duplicate).
- Register maps with scaling, offsets, limits, 16-bit, 32-bit, float32, both
  word orders and an optional simulation block.
- Policy engine: allow and deny globs, per-tag limits, interlocks with eight
  comparators, sliding-window rate limits, unit and area scoping.
- Three policy modes: `enforce`, `dry-run` and `monitor`, with the mode recorded
  in every audit entry.
- Two-phase confirmation with HMAC tokens bound to device, unit, tag, value,
  actor and expiry.
- Emergency lockout flag, creatable from MCP but clearable only from the CLI.
- SHA-256 hash-chained audit log with resume and verification.
- MCP server over stdio: 9 tools, 4 resources, 2 resource templates, protocol
  versions 2025-06-18, 2025-03-26 and 2024-11-05.
- CLI: `serve`, `mcp`, `read`, `write`, `scan`, `conformance`, `tags`, `audit`,
  `lockout`, `doctor`, `demo`.
- 18-check Modbus conformance suite with a JSON report.
- 224 tests, 85% branch coverage, ruff clean, Python 3.10 to 3.13.
- Documentation: policy reference, register maps, MCP setup, architecture,
  conformance and threat model. Chinese and English READMEs.

### Known limitations

- Real serial hardware was not exercised in this release. The framing layer is
  tested, the physical path is not.
- No TLS, no user accounts. Modbus has neither either.
- Function codes beyond 01 to 06, 15 and 16 are answered with
  `ILLEGAL_FUNCTION`.
- Policy is loaded at start-up, no hot reload.
- One process per audit file.

[0.1.0]: https://github.com/249384428-cpu/plcgate/releases/tag/v0.1.0
