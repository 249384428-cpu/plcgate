# Architecture

The goal is narrow: put a reviewable gate between an AI agent and a Modbus
device, and make that gate testable without a plant. Everything else follows
from those two sentences.

## Layers

```
MCP client (Claude Desktop, DSH, Cursor, ...)
        │  newline-delimited JSON-RPC 2.0 on stdio
        ▼
McpServer                      src/plcgate/mcp/server.py
  9 tools, 4 resource kinds, no SDK
        │  Decision / WriteOutcome
        ▼
PolicyEngine                   src/plcgate/policy/engine.py
  allow list, limits, interlocks, rate limit, confirmation tokens
        │  read_tag / write_tag
        ▼
TagDevice                      src/plcgate/device.py
  register map (tags, scaling) + one AreaIO
        │
        ├──────────────► StoreIO ──► DataStore        (in-process simulator)
        └──────────────► PduIO   ──► Transport ──► PLC (TCP, RTU-over-TCP, serial)
                                        │
                                        ▼
                             MBAP / RTU framing, CRC, FC 01..06, 15, 16
```

The lower half of that diagram is also used on its own: `plcgate serve` is the
simulator, `plcgate conformance` is the client, `plcgate read` is a raw probe.

## Lifecycle of a write

1. The client calls `plc_write_tag` with `device`, `tag`, `value`.
2. `McpServer._tool_write_tag` resolves the device and calls
   `PolicyEngine.execute_write`.
3. The engine takes its write lock, so decisions and rate-limit accounting are
   serialised even if a client pipelines tool calls.
4. `_evaluate_write` walks the check list (device, unit, tag, lockout, area,
   deny, allow, encoding, limits, interlocks, budget).
5. Interlocks call back into `TagDevice.read_tag`, which may issue a Modbus read
   to the same device.
6. Mode handling: `dry-run` returns without writing, `monitor` converts policy
   denials into `monitored` writes, `enforce` continues.
7. If the policy requires confirmation, the engine issues an HMAC ticket and
   returns `confirmation_required`. Nothing is written.
8. With a valid ticket the engine calls `TagDevice.write_tag`, which reads the
   old value, encodes the new one, writes it, reads it back and reports whether
   the readback matches.
9. The audit log appends one entry with decision, before, after, words and
   actor. The entry carries `prev_hash` and its own `hash`.
10. The tool returns text plus `structuredContent` with the decision, the write
    result and the audit sequence number.

A denial short-circuits at step 4 and still produces an audit entry with
`executed: false`.

## Modules

| Module | Responsibility | Notably not its job |
| --- | --- | --- |
| `modbus/crc.py` | CRC-16/MODBUS, table and bitwise | |
| `modbus/pdu.py` | Encode/decode PDUs, validate quantity and byte counts | Socket I/O |
| `modbus/mbap.py` | 7-byte MBAP header, stream decoder for fragmentation | Naming registers |
| `modbus/rtu.py` | RTU framing, role-aware length derivation, resync | Serial timing |
| `modbus/datastore.py` | Four sparse areas, function dispatch, exception mapping | Tag names |
| `modbus/transport.py` | Sockets, RTU-over-TCP, optional serial, transaction ids, timeout recovery | Policy |
| `client.py` | Typed reads and writes, response validation | Retries |
| `server.py` | Threaded simulator, unit dispatch, fault injection hook, counters | Persistence |
| `model.py` | Tag, Unit, DeviceConfig, scaling, 32-bit and float32 layout | Address validation against a device |
| `config.py` | Load and validate register maps | Hot reload |
| `faults.py` | Deterministic drop/delay/exception/corrupt/duplicate rules | Protocol logic |
| `sim.py` | Signal patterns for believable values | Physics |
| `device.py` | Map plus `AreaIO`, block planning, engineering values | Authorisation |
| `audit.py` | JSON Lines, hash chain, resume, verification | Log shipping |
| `policy/model.py` | Policy schema and parsing | Enforcement |
| `policy/engine.py` | Decision order, limits, interlocks, rate limit, tokens | Talking Modbus directly |
| `mcp/server.py` | JSON-RPC, tool schemas, resources, text rendering | Policy decisions |
| `conformance.py` | 18 protocol checks and a report | Certification |
| `cli.py` | Command dispatch | Business logic |
| `demo.py` | Self-contained end-to-end demonstration | Production use |

## Decisions

### Zero runtime dependencies

Plant networks are often air-gapped, and "install these 40 packages" is how a
tool does not get used. The MCP server therefore implements newline-delimited
JSON-RPC directly instead of using the Python SDK, and the Modbus stack is
byte-level.

Trade-off: no async, no TLS, no schema validation library. All three are
acceptable for a stdio bridge that talks to one device at a time.

### `AreaIO` as the narrow waist

Everything above `device.py` sees tags and engineering values. Everything below
it sees unit id, area, address and words. That is why the policy engine, the MCP
layer and the tests work identically against an in-process store and a socket.

### Policy fails closed

Missing policy file, missing device entry, unknown unit, unknown tag, unreadable
interlock: all deny. The default document allows reads and refuses writes. A
misconfigured deployment is annoying, not dangerous.

### Confirmation is a token, not a boolean

A boolean `confirm: true` is something an agent can produce by itself. A token
is an HMAC over device, unit, tag, value, actor and expiry, signed with a key
that lives only in the process. It forces a round trip through the human and
makes replay across values, tags or time fail.

### The audit log is a chain

A plain JSON log can be edited. Each entry hashing the previous one means a
changed value, a deleted line or a reordered file is detectable, and the
verifier names the first bad entry.

Residual gap: deleting the whole file is not detectable by the file alone. Ship
the log somewhere append-only for real deployments.

### Sparse data stores

A store is a dict per area, not a 10 000 element list. Memory stays tiny, any
address inside the configured size works, and snapshots for tests are cheap.

### Reads are planned as blocks

`TagDevice.read_many` sorts tags by area and address, merges contiguous ones
into one request and respects the 125 register and 2000 bit limits. Reading 100
tags from a map does not mean 100 round trips.

### Faults are deterministic

Every rule is matched by unit and function code, then by probability, every-nth
or a hard limit, driven by a seeded generator. A failing CI run can be replayed
exactly with the same seed.

### Threads, not asyncio

The server needs one accept loop and one thread per connection. The client needs
one socket and one lock. Measured on loopback: about 8 500 single-register reads
per second, 0.117 ms per request. Async would add complexity for a workload
that is dominated by the device, not the runtime.

## Threading and shutdown

| Component | Threads | Shared state |
| --- | --- | --- |
| `ModbusServer` | 1 accept + 1 per connection (daemon) | `ServerStats` with a lock, per-connection decoder |
| `SocketTransport` | caller's thread | one socket plus a lock, transaction counter |
| `PolicyEngine` | caller's thread | one write lock, limiters with their own locks |
| `PatternEngine` | 1 (daemon) | writes through `DataStore`'s lock |
| `AuditLog` | caller's thread | append lock, sequence counter |

`stop()` sets an event, closes the listener and every client socket, joins the
accept thread. Sockets are closed rather than politely shut down because a
simulator should never hang on exit.

The client closes and reopens its socket after a timeout. A late response would
otherwise be read as the answer to the next request, and every subsequent
reply would be off by one.

## Error taxonomy

| Exception | Meaning | Typical source |
| --- | --- | --- |
| `ConfigError` | Bad map, policy or argument | Load time, tool arguments |
| `TransportError` | Link failed, refused, timed out | Socket, serial |
| `ProtocolError(code)` | Frame violates the spec | Codec, client validation |
| `DeviceException(function, code)` | Device answered with an exception PDU | A real PLC, injected faults |
| `PolicyDenied` | Engine refused | Programmatic use |
| `PlcgateError` | Base class | CLI catches it and exits 2 |

The CLI turns any `PlcgateError` into a one-line message on stderr and exit
status 2, so shell scripts do not have to parse tracebacks.

## Testing strategy

| File | Focus |
| --- | --- |
| `test_crc.py` | Published CRC vectors, table vs bitwise |
| `test_pdu.py` | Quantity limits, byte counts, malformed frames, response validation |
| `test_framing.py` | Byte-at-a-time MBAP, pipelined frames, RTU resync |
| `test_datastore.py` | Areas, ranges, exception mapping, snapshots |
| `test_model.py` | Scaling, signed and 32-bit values, float32, config validation |
| `test_device.py` | Block planning, read/write round trips, quality flags |
| `test_server_client.py` | Real sockets: all function codes, fragmentation, pipelining, concurrency, RTU |
| `test_faults.py` | Rule matching, probabilities, and each fault action end to end |
| `test_policy.py` | Check order, limits, interlocks, tokens, modes, rate limit, parsing |
| `test_audit.py` | Chain integrity, tampering, resume, Unicode |
| `test_mcp.py` | Handshake, stdio framing, all nine tools, resources, errors |
| `test_conformance.py` | Green on the simulator, red on a faulty one, skips on bad addresses |
| `test_cli.py` | Every subcommand, exit codes, `demo` |
| `test_sim.py` | Pattern ranges and the pattern thread |
| `test_transport.py` | URL parsing, memory transport, connect failures |

224 tests, 85% branch coverage. The suite runs on `unittest` alone (no install)
and under `pytest`.

## Performance

Measured on 2026-12-08, CPython 3.13.14, Windows 11, loopback TCP, one client
thread:

| Workload | Result |
| --- | --- |
| Single-register reads | 2 000 in 0.233 s, about 8 570 req/s, 0.117 ms each |
| 16-register block reads | 200 in 0.028 s, about 7 080 req/s |

These numbers describe the simulator on loopback, not a PLC over a slow RS-485
line. They exist to show that plcgate is not the bottleneck.

## Deliberately missing

- async client and server APIs
- TLS and user authentication
- function codes beyond 01 to 06, 15 and 16
- register persistence across restarts
- policy hot reload
- multi-master coordination between plcgate instances
- log shipping to syslog or a SIEM
