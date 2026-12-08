# Conformance suite

`plcgate conformance` is an 18-check acceptance test for a Modbus TCP server.
It is aimed at the mistakes that actually break integrations, not at
certification.

```bash
plcgate conformance --host 192.168.0.10 --port 502 --unit 1 --address 9000
```

```console
plcgate conformance  target=127.0.0.1:15078  unit=1
  PASS  read holding registers            4 registers: [0, 0, 0, 0]
  PASS  read input registers              2 registers: [0, 0]
  PASS  read coils                        8 coils: 00000000
  PASS  read discrete inputs              8 inputs: 00000000
  PASS  write single register             0x1234 echoed and verified
  PASS  write single coil                 on then off, both verified
  PASS  write multiple registers          4 registers verified
  PASS  write multiple coils              10 coils verified
  PASS  illegal function -> 01            answered 0xC1/0x01
  PASS  illegal address -> 02             exception 0x02 as expected
  PASS  quantity 0 -> 03                  exception 0x03 as expected
  PASS  quantity 126 -> 03                exception 0x03 as expected
  PASS  FC05 value 0x1234 -> 03           exception 0x03 as expected
  PASS  FC16 byte count mismatch -> 03    exception 0x03 as expected
  PASS  FC15 byte count mismatch -> 03    exception 0x03 as expected
  PASS  truncated PDU -> 03               exception 0x03 as expected
  PASS  server survives malformed frames  answered a read after 4 malformed frames: [4660]
  PASS  100 sequential reads              100 reads in 10.3 ms (9708 req/s)
18 passed, 0 failed, 0 skipped in 0.033s
```

## What each check proves

| Check | Why it matters |
| --- | --- |
| `read_holding`, `read_input`, `read_coils`, `read_discrete` | All four read codes answer with a byte count that matches the payload. A wrong byte count is the most common reason a client library misparses a device |
| `write_register`, `write_coil` | FC05/FC06 echo the request, and the value survives a read back |
| `write_multi_registers`, `write_multi_coils` | FC15/FC16 accept a block and the block reads back unchanged |
| `illegal_function` | An unknown function code gets an exception PDU with the high bit set, not silence and not a normal reply |
| `illegal_address` | Out-of-range access gets `0x02`. A server that clamps addresses silently is a hazard |
| `count_zero` | Quantity 0 is rejected with `0x03` instead of returning an empty answer |
| `count_too_large` | 126 registers is over the protocol limit of 125 and gets `0x03` |
| `coil_bad_value` | FC05 accepts only `0xFF00` and `0x0000`. Other values must be `0x03` |
| `fc16_byte_count`, `fc15_byte_count` | A byte count that disagrees with the quantity is rejected, not trusted |
| `truncated_pdu` | A short PDU gets `0x03` instead of crashing the connection |
| `survives_bad_frames` | After four malformed frames the server still answers a normal read |
| `stability` | 100 sequential reads complete without timeouts, drift or a slow leak |

## Running against a real device

- `--address` must point at scratch registers you are allowed to write. The
  suite writes there: 0x1234 to one register, a four-register block at
  `address + 4`, and ten coils at `address + 8`.
- `illegal_address` reads ten registers at 65000. A device with a larger
  address space will answer normally, and that check fails. That is a limitation
  of a fixed probe, not a device fault, and it is why the report is advisory
  rather than a certificate.
- The suite always uses FC03 to check that the scratch address is reachable.
  Devices that only implement coils will report `skip` for write checks and
  fail the read checks.
- Nothing is left behind: the only addresses written are the scratch block.
- Use `--timeout` to match the device. Default is 2 seconds.

## Report format

`--json report.json` writes:

```json
{
  "target": "127.0.0.1:15020",
  "unit": 1,
  "address_base": 9000,
  "ok": true,
  "passed": 18,
  "failed": 0,
  "skipped": 0,
  "duration_s": 0.041,
  "checks": [
    {
      "id": "read_holding",
      "name": "read holding registers",
      "status": "pass",
      "detail": "4 registers: [0, 0, 0, 0]",
      "duration_ms": 1.2
    }
  ]
}
```

Exit status is 0 when every check passes or skips, 1 when any check fails, 2 on
a usage or configuration error. That is enough for a CI gate.

## In CI

```yaml
- name: Start simulator
  run: |
    python -m plcgate serve --config examples/water_plant.json --port 15020 --quiet &
    sleep 2
- name: Conformance
  run: python -m plcgate conformance --host 127.0.0.1 --port 15020 --unit 1 --json report.json
```

The project's own CI does the same thing, in-process, through
`tests/test_conformance.py`, plus a fault-injected run that must fail.

## What this does not do

- It does not certify compliance with the Modbus specification. That needs the
  official test suite, a scope and a signature.
- It does not test timing, retries, broadcast, gateway behaviour, 32-bit word
  ordering or device-specific quirks.
- It does not test function codes outside 01 to 06, 15 and 16.
- It does not validate the contents of a register map or whether writing to
  that address is safe. That is what the policy engine is for.
