# Security policy

## Supported versions

| Version | Supported |
| --- | --- |
| 0.1.x | yes |

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private
vulnerability reporting on this repository (Security, then "Report a
vulnerability"), or contact the maintainers directly.

Include:

- what you did, step by step
- what you expected and what happened
- the version (`plcgate --version`), Python version and OS
- the smallest register map and policy that reproduce it
- whether the issue affects the protocol codec, the policy engine, the audit
  chain, the MCP bridge or the CLI

You can expect an acknowledgement within a few days. This is a small project
maintained by volunteers, so please allow reasonable time before disclosing
publicly.

## Scope

In scope:

- the Modbus codec and framing (a frame that can crash, hang or desync the
  server or client)
- the policy engine (a write that should be refused but is executed, a
  confirmation token that can be reused or forged, a rate limit that can be
  bypassed)
- the audit chain (an edit that passes verification)
- the MCP bridge (a tool argument that escapes validation, a crash on malformed
  JSON-RPC)
- the CLI (argument injection, path traversal in `--audit` or `--config`)

Out of scope, by design:

- **Modbus has no authentication.** Anyone who can reach the device can bypass
  plcgate entirely. That is a property of the protocol, documented in
  [docs/threat-model.md](docs/threat-model.md).
- **Monitor mode executes writes that policy would deny.** That is its
  documented purpose and not a vulnerability.
- **The lockout flag is a file.** Someone with shell access can delete it.
- **No TLS.** Run it on a private network.
- **Denial of service by opening thousands of connections.** The simulator has
  no connection limit in this release. Do not expose it to untrusted networks.
- **Physical safety.** plcgate is not a safety instrument and must not be used
  in an emergency stop circuit.

## Testing on real equipment

Do not test exploits against a plant you do not own. Use the bundled simulator
(`plcgate serve --config examples/water_plant.json`) or your own test bench.

## Hardening checklist for deployments

See the deployment checklist at the end of
[docs/threat-model.md](docs/threat-model.md).
