# plcgate

**A safety gate between AI agents and industrial Modbus devices.**

[![CI](https://github.com/249384428-cpu/plcgate/actions/workflows/ci.yml/badge.svg)](https://github.com/249384428-cpu/plcgate/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Coverage](https://img.shields.io/badge/coverage-85%25-brightgreen)](docs/architecture.md)
[![Runtime deps](https://img.shields.io/badge/runtime%20deps-zero-brightgreen)](pyproject.toml)

An agent that can write to a PLC is a liability until someone can answer three
questions: which tags may it touch, under which conditions, and who approved the
last write. plcgate is the layer that answers them. It speaks Modbus TCP and
RTU, exposes nine MCP tools, refuses writes that break an engineer-written
policy, demands a second confirmation for dangerous ones, and keeps a
hash-chained audit log.

It also ships the two things you need to trust it without hardware: a
fault-injecting PLC simulator and a Modbus conformance suite.

```console
$ plcgate demo
[2/9] conformance over TCP
      18 passed, 0 failed, 0 skipped in 0.029s
[5/9] start the pump while the valve is closed
      REFUSED (interlock_failed): valve_open is False, expected equals True:
      open the discharge valve before starting the pump
[6/9] open the valve: confirmation required, then executed
      valve_open = True (was False) [coil[1] raw [1]] verified
done: 18/18 conformance checks, 149 Modbus requests, 6 audit entries, 0 failure(s)
```

That transcript is not a mock-up. `plcgate demo` starts a real Modbus TCP
server on an ephemeral port, runs the conformance suite against it over a
socket, then drives the MCP bridge through a denied interlock, a two-phase
confirmed write and an audit verification. The full output is in
[docs/demo-output.txt](docs/demo-output.txt).

## Why this exists

Plenty of projects expose Modbus registers to an LLM. Almost none answer the
question a plant manager asks next: *what stops it?*

Modbus itself has no authentication, no authorisation and no audit trail. A
"Modbus MCP server" that maps `write_register` straight onto FC06 is therefore a
remote control for the plant with a chat window attached. plcgate puts the
missing layer in front of it:

| Risk | What plcgate does |
| --- | --- |
| Agent writes the wrong register | Writes are allow-listed by tag name, everything else is denied |
| Agent writes a dangerous value | Per-tag min/max/enum limits, checked before encoding |
| Agent starts a pump with a closed valve | Interlocks read live tags and fail closed if they cannot be read |
| Agent writes ten times a second | Sliding-window rate limits per tag |
| Agent writes something plausible but wrong | Two-phase confirmation: the tool returns a short-lived token that a human has to approve |
| Nobody knows what happened | Every decision, allowed or denied, goes into a SHA-256 hash-chained audit log |
| Agent hides the evidence | `plcgate audit verify` reports the first tampered entry |
| Agent keeps hammering a broken device | Every failure is reported with a machine-readable code, never swallowed |

## What is in the box

| Component | What it does |
| --- | --- |
| **Modbus stack** | MBAP and RTU framing, FC 01/02/03/04/05/06/15/16, correct exception codes, TCP fragmentation and pipelining, CRC-16, RTU-over-TCP, optional real serial |
| **Policy engine** | Allow/deny globs, value limits, interlocks, rate limits, unit and area scoping, three modes (enforce, dry-run, monitor) |
| **Two-phase confirmation** | HMAC tokens bound to device, tag, value, actor and a short expiry |
| **Audit log** | JSON Lines with a SHA-256 chain, resume after restart, tamper detection |
| **Simulator** | Multi-unit Modbus TCP/RTU server, register maps, signal patterns, deterministic fault injection |
| **Conformance suite** | 18 protocol checks that run against the simulator or a real device, JSON report for CI |
| **MCP bridge** | 9 tools, 4 resource kinds, stdio JSON-RPC, no third-party SDK |
| **CLI** | `serve`, `mcp`, `read`, `write`, `scan`, `conformance`, `tags`, `audit`, `lockout`, `doctor`, `demo` |

Zero runtime dependencies. That is deliberate: plant networks are often
air-gapped, and an engineer should be able to copy one folder onto a laptop and
run it.

## Install

Python 3.10 or newer, nothing else:

```bash
git clone https://github.com/249384428-cpu/plcgate.git
cd plcgate
python -m venv .venv
.venv/Scripts/python -m pip install -e .        # Windows
# .venv/bin/python -m pip install -e .          # Linux / macOS
```

Optional extras:

```bash
pip install -e ".[serial]"   # real RS-485 adapters via pyserial
pip install -e ".[yaml]"     # register maps in YAML
pip install -e ".[dev]"      # pytest, coverage, ruff
```

## Quick start: simulator plus agent

Terminal 1, a plant on localhost:

```bash
plcgate serve \
  --config examples/water_plant.json \
  --port 15020 \
  --dynamics \
  --faults examples/faults.json
```

```console
plcgate 0.1.0 serving mbap on 127.0.0.1:15020 (units 1, 2)
fault rules: noisy-read-path, slow-hmi-link, busy-dosing-skid, crc-trouble
dynamics: 6 patterns
```

Terminal 2, the MCP bridge in front of it:

```bash
plcgate mcp \
  --config examples/water_plant.json \
  --target tcp://127.0.0.1:15020 \
  --policy examples/water_plant.policy.json \
  --audit audit.jsonl \
  --lockout-file lockout.flag
```

Wire it into an MCP client. Claude Desktop style:

```json
{
  "mcpServers": {
    "plcgate": {
      "command": "plcgate",
      "args": [
        "mcp",
        "--config", "/absolute/path/examples/water_plant.json",
        "--target", "tcp://127.0.0.1:15020",
        "--policy", "/absolute/path/examples/water_plant.policy.json",
        "--audit", "/absolute/path/audit.jsonl",
        "--lockout-file", "/absolute/path/lockout.flag"
      ]
    }
  }
}
```

No hardware at all? Keep the registers in the bridge process:

```bash
plcgate mcp --config examples/water_plant.json --simulate --dynamics \
            --policy examples/water_plant.policy.json --audit audit.jsonl
```

More client examples in [docs/mcp-setup.md](docs/mcp-setup.md).

## Policy in one screen

```json
{
  "mode": "enforce",
  "lockout_file": "lockout.flag",
  "devices": {
    "water-plant": {
      "units": [1, 2],
      "read": { "areas": ["coil", "discrete", "holding", "input"], "max_count": 125 },
      "write": {
        "allow": ["pump1_run", "inlet_valve", "level_setpoint", "dose_setpoint"],
        "deny": ["*_reset"],
        "require_confirm": true,
        "rate_limit": { "count": 5, "per_seconds": 30 },
        "limits": {
          "level_setpoint": { "min": 0.5, "max": 6.0 },
          "dose_mode": { "values": [0, 1, 2] }
        }
      },
      "interlocks": [
        {
          "writing": ["pump1_run"],
          "require_tag": "inlet_valve",
          "op": "equals",
          "value": true,
          "message": "open the inlet valve before starting a pump"
        }
      ]
    }
  }
}
```

Every write walks the same order and stops at the first failure. The refusal
carries the failed check, so the agent can explain itself instead of retrying
blindly:

```console
$ plcgate mcp ...   # then, from the agent:
plc_write_tag  {"device": "water-plant", "tag": "pump1_run", "value": true}
REFUSED (interlock_failed): inlet_valve is False, expected equals True:
open the inlet valve before starting a pump
  - interlocks: inlet_valve is False, expected equals True
```

Full reference: [docs/policy.md](docs/policy.md).

## Two-phase confirmation

`require_confirm: true` means a token, not a boolean. The first call returns a
ticket bound to this exact device, tag, value, actor and expiry:

```json
{
  "status": "confirmation_required",
  "confirm": {
    "token": "v1.1796698349.8e4e3e10b1a8e2bde65912f196b404a9",
    "expires_at": 1796698349,
    "instructions": "Ask the operator to approve this exact write, then call the tool again with confirm=true and confirm_token set to this token."
  }
}
```

The agent can only proceed by asking the human and passing both flags back. A
token for `4.5 m` cannot be replayed for `5.5 m`, another tag, another unit or
after it expires. That turns "the model said it was approved" into something
verifiable.

## Audit log

```console
$ plcgate audit verify --path audit.jsonl
6 entries verified
$ plcgate audit verify --path tampered.jsonl
entry 4: hash mismatch, content changed
```

Each line contains `seq`, `ts`, `prev_hash`, `hash` plus the decision, the
reason, the raw words written, the before and after values and the actor.
Removing a line, editing a value or reordering entries breaks the chain.

## Safety model, honestly

plcgate is defence in depth, not a safety instrument.

| Layer | Stops | Does not stop |
| --- | --- | --- |
| Modbus allow list | Wrong tag, typo, hallucinated register | Someone with a Modbus client and network access |
| Value limits and interlocks | Out-of-range setpoints, pumps started dry | A wrong limit written by an engineer |
| Confirmation token | Unattended writes | A human who clicks approve without looking |
| Audit chain | After-the-fact edits to the log | Deleting the whole file |
| Lockout flag | Every write, until an operator clears it | Someone deleting the flag file |

There is no TLS and no user database. Put it on a management VLAN or behind a
tunnel, and treat the audit file like production data. Read
[docs/threat-model.md](docs/threat-model.md) before pointing this at anything
that moves water, gas or electricity. It is not SIL-rated, not PL-rated, and
must not be part of an emergency stop circuit.

## CLI

| Command | Purpose |
| --- | --- |
| `plcgate demo` | End-to-end demo, prints real numbers |
| `plcgate serve --config MAP --dynamics` | Run the simulator (MBAP or RTU over TCP) |
| `plcgate mcp --config MAP --policy POLICY` | Run the MCP bridge on stdio |
| `plcgate tags --config MAP` | Print a register map as a table |
| `plcgate read --target tcp://host:502 --address 100` | Raw read |
| `plcgate write --target ... --value 1 --yes` | Raw write, requires `--yes` |
| `plcgate scan --host 192.168.0.10` | Find responding unit ids and functions |
| `plcgate conformance --host ... --port ...` | Run the 18 protocol checks |
| `plcgate audit verify --path audit.jsonl` | Verify the hash chain |
| `plcgate lockout set/clear/status --path lockout.flag` | Operator emergency stop |
| `plcgate doctor` | Self check: CRC, PDU, optional deps, fail-closed default |

## Conformance suite

`plcgate conformance` is aimed at the mistakes that actually break
integrations:

| Check | What it proves |
| --- | --- |
| `read_holding`, `read_input`, `read_coils`, `read_discrete` | The four read function codes answer with well-formed frames |
| `write_register`, `write_coil`, `write_multi_registers`, `write_multi_coils` | Writes echo correctly and read back |
| `illegal_function` | Unsupported FC gets `0x01` with the high bit set, not silence |
| `illegal_address` | Out-of-range access gets `0x02` |
| `count_zero`, `count_too_large` | Quantity limits get `0x03` |
| `coil_bad_value` | FC05 accepts only `0xFF00` and `0x0000` |
| `fc16_byte_count`, `fc15_byte_count` | Byte counts are validated instead of trusted |
| `truncated_pdu` | A short PDU gets `0x03` |
| `survives_bad_frames` | The server still answers after four malformed frames |
| `stability` | 100 sequential reads without drift or leak |

Run it against a real device with `--address` pointing at a scratch register you
are allowed to write. The JSON report is designed for CI gates. Details and
caveats: [docs/conformance.md](docs/conformance.md).

## Project layout

```
src/plcgate/
  modbus/        crc, pdu codec, mbap, rtu, datastore, transports
  client.py      typed client that validates every response
  server.py      threaded MBAP / RTU-over-TCP simulator
  model.py       tags, units, scaling, 32-bit and float32 words
  config.py      register map loading and validation
  faults.py      deterministic fault injection
  sim.py         signal patterns
  device.py      TagDevice: map plus AreaIO (local or remote)
  audit.py       hash-chained JSON Lines audit log
  policy/        policy model, engine, confirmation tokens
  mcp/           MCP stdio server, tools and resources
  conformance.py 18 protocol checks
  cli.py         command line entry point
  demo.py        self-contained end-to-end demo
tests/           224 tests, unittest and pytest compatible
docs/            policy, maps, MCP setup, architecture, threat model
examples/        water plant map, policy, fault rules
```

## Design decisions

**No dependencies.** The MCP server speaks newline-delimited JSON-RPC directly
instead of pulling an SDK. The Modbus codec is byte-level. A plant laptop with
CPython is enough.

**The client validates responses.** `ModbusClient` checks function codes, byte
counts and payload lengths. A device that answers with garbage raises, it does
not silently decode.

**Policy fails closed.** No policy file means reads only. An unknown device,
unit, tag or area is denied, not defaulted to allowed. An interlock that cannot
be read denies the write.

**The agent can stop the plant but not restart it.** `plc_emergency_stop`
creates the lockout flag. Clearing it requires CLI access on the machine.

**Monitor mode is a commissioning tool.** It executes writes that policy would
deny and records `monitored`. It is loud on purpose and should never be the
steady state.

More in [docs/architecture.md](docs/architecture.md).

## Measured, not claimed

Numbers from this tree on 2026-12-08, CPython 3.13.14, Windows 11:

| Metric | Result |
| --- | --- |
| Tests | 224 passed, 0 failed, under 3 s with unittest and under 5 s with pytest |
| Python versions | 3.10.22, 3.12.3 and 3.13.14 each run the full suite green |
| Coverage | 85% branch coverage, 3339 statements |
| Conformance | 18/18 checks against the bundled simulator |
| Lint | `ruff check src tests` clean |
| Runtime deps | 0 |

Reproduce:

```bash
python -m unittest discover -s tests
python -m coverage run -m pytest && python -m coverage report
plcgate conformance --host 127.0.0.1 --port 15020
```

## Comparison

| Project | What it is | How plcgate differs |
| --- | --- | --- |
| `pymodbus` | Mature Modbus client/server library | plcgate is not a general library; it is an authorisation layer plus the tooling to test it. If you need every function code and every transport, use pymodbus |
| Modbus MCP servers | Publish registers as MCP tools | Most map tool calls straight onto read/write. plcgate adds policy, interlocks, two-phase confirmation, audit and a simulator to test against |
| ModbusPal | Java GUI slave simulator | plcgate is scriptable, headless, CI-friendly and speaks MCP |
| `diagslave` | Free Modbus slave, closed source | plcgate is MIT, in Python, with fault injection and a policy layer |

## Limitations

- Modbus has no authentication. Anyone who can reach the PLC can bypass
  plcgate. It is an authorisation layer for agents, not a network control.
- Not certified for functional safety. Do not use it for emergency stops.
- One plcgate process owns the audit file. Two bridges writing the same file
  will interleave badly, so use one file per deployment.
- Policy is loaded at start-up. Changing it means restarting the bridge.
- The real serial path (`--target serial://COM3`) is implemented and unit
  tested through the framing layer, but was not exercised against physical
  RS-485 hardware in this release. Test it on a bench first.
- Only function codes 01 to 06, 15 and 16 are supported. Anything else is
  answered with `ILLEGAL_FUNCTION`, which is correct for a server but means
  plcgate is not a full Modbus stack.

## Documentation

- [Policy reference](docs/policy.md)
- [Register maps and scaling](docs/register-maps.md)
- [MCP setup for Claude Desktop, DSH and other clients](docs/mcp-setup.md)
- [Architecture and design decisions](docs/architecture.md)
- [Conformance suite](docs/conformance.md)
- [Threat model](docs/threat-model.md)

Chinese README: [README.zh-CN.md](README.zh-CN.md).

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md)
first, run `python -m unittest discover -s tests` and `ruff check src tests`
before pushing. Security reports: [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE).
