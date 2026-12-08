# Connecting an MCP client

plcgate speaks the MCP stdio transport: newline-delimited JSON-RPC 2.0 on stdin
and stdout. The protocol version negotiated is `2025-06-18`, with `2025-03-26`
and `2024-11-05` also accepted. Nothing is written to stdout except protocol
messages; logs go to stderr, so `2>` is safe.

Start the bridge:

```bash
plcgate mcp \
  --config examples/water_plant.json \
  --target tcp://127.0.0.1:15020 \
  --policy examples/water_plant.policy.json \
  --audit audit.jsonl \
  --lockout-file lockout.flag \
  --actor "claude-desktop"
```

| Flag | Meaning |
| --- | --- |
| `--config` | Register map, repeatable |
| `--target` | `tcp://host:port` or `rtu://host:port`, overrides the map |
| `--policy` | Policy file. Without it every write is refused |
| `--audit` | Audit log path. Highly recommended |
| `--lockout-file` | Override the policy's lockout flag path |
| `--actor` | Name recorded in the audit log |
| `--mode` | Override the policy mode: `enforce`, `dry-run`, `monitor` |
| `--simulate` | Keep registers in-process, no socket, no hardware |
| `--dynamics` | With `--simulate`, animate the simulation patterns |

## Tools

| Tool | Arguments | Returns |
| --- | --- | --- |
| `plc_list_devices` | none | Devices, units, tag counts, writable tags, mode |
| `plc_device_map` | `device`, `unit?` | Full tag catalogue with scale, unit and access |
| `plc_read_tags` | `device`, `unit?`, `tags?` | Engineering values, raw words, quality per tag |
| `plc_read_area` | `device`, `area`, `address`, `count?`, `unit?` | Raw words or bits |
| `plc_write_tag` | `device`, `tag`, `value`, `confirm?`, `confirm_token?`, `reason?` | Decision, before/after, audit sequence |
| `plc_policy_explain` | `device`, `tag?` | Rules that apply, and whether a tag is writable |
| `plc_audit_verify` | `tail?` | Hash chain verification plus recent entries |
| `plc_emergency_stop` | `reason?` | Creates the lockout flag. Cannot be undone from MCP |
| `plc_status` | none | Mode, lockout, audit position, counters |

All tools return `content` with human-readable text and `structuredContent`
with the machine-readable form. A refusal has `isError: true`, a
`decision.code` and the failed check.

## Resources

| URI | Content |
| --- | --- |
| `plcgate://devices` | JSON summary of configured devices |
| `plcgate://devices/{device}/map` | The register map of one device |
| `plcgate://policy/{device}` | Allow list, deny list, confirmation and interlocks |
| `plcgate://audit/tail` | Last 20 audit entries, one JSON object per line |

Resource templates are declared for the two parameterised URIs. There are no
prompts in this release.

## Claude Desktop

`%APPDATA%\Claude\claude_desktop_config.json` on Windows,
`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS:

```json
{
  "mcpServers": {
    "plcgate": {
      "command": "plcgate",
      "args": [
        "mcp",
        "--config", "C:/plants/water_plant.json",
        "--target", "tcp://127.0.0.1:15020",
        "--policy", "C:/plants/water_plant.policy.json",
        "--audit", "C:/plants/audit.jsonl",
        "--lockout-file", "C:/plants/lockout.flag"
      ]
    }
  }
}
```

On Windows use forward slashes or doubled backslashes in JSON. If `plcgate` is
not on `PATH`, point `command` at `.venv\Scripts\plcgate.exe`.

## Cursor and other `mcpServers` clients

`~/.cursor/mcp.json` (or `.cursor/mcp.json` inside a project) uses the same
shape:

```json
{
  "mcpServers": {
    "plcgate-sim": {
      "command": "python",
      "args": ["-m", "plcgate", "mcp", "--config", "examples/water_plant.json",
               "--simulate", "--dynamics",
               "--policy", "examples/water_plant.policy.json",
               "--audit", "audit.jsonl"]
    }
  }
}
```

`--simulate` is the fastest way to let a client try the tools with no plant
behind them.

## VS Code, Continue, Zed and friends

If the client accepts a command, arguments and an optional environment, keep the
`command`/`args` pair above and map it to that client's key name. There is no
HTTP endpoint to configure: plcgate is stdio only.

## A raw session

Any client can be replaced by two pipes:

```console
$ printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","clientInfo":{"name":"curl"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | plcgate mcp --config examples/water_plant.json --simulate --policy examples/water_plant.policy.json
```

The response to `initialize` reports the protocol version, the server version,
the capability set and a short instruction block. `notifications/initialized`
produces no output. On EOF the bridge exits with status 0.

## Driving a confirmation from a client

1. Call `plc_write_tag` without `confirm`. The result has
   `decision.status = confirmation_required`, `isError: false`, and a
   `decision.confirm.token`.
2. Show the operator `decision.message` and `decision.preview` (tag, value,
   current value).
3. Only after the human agrees, call again with `confirm: true` and the
   `confirm_token`.

Tokens last 120 seconds by default and are bound to that exact write. If the
operator hesitates, the retry fails with `invalid_confirmation`; ask for a new
ticket.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Client says the server exited immediately | The command is not found. Use an absolute path to `plcgate.exe`, or `python -m plcgate` |
| `REFUSED (tag_not_allowlisted)` on a tag that exists | The policy has no `allow` entry for it. This is the fail-closed default |
| `REFUSED (device_not_configured)` | The policy `devices` key does not match the map's `id` |
| Every write returns `confirmation_required` | Expected with `require_confirm: true`. Pass the token back |
| `TransportError: cannot connect` | The simulator or PLC is not listening, or the unit id is wrong |
| Nothing on stdout | Logs go to stderr. Check `plcgate mcp ... 2>mcp.log` |
| Audit chain broken | Something edited the file. `plcgate audit verify --path` names the entry |

## Security notes for client setup

- Run the bridge with the least privilege that works: one config file, one
  policy, one audit file.
- Do not put credentials in the MCP config; plcgate needs none. Modbus has
  none either, which is exactly why the policy layer exists.
- Keep `--actor` meaningful. It is what the audit log says when a write is
  questioned.
- Do not run two bridges against the same audit file. One file per deployment.
