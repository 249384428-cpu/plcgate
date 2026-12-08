# Examples

| File | What it is |
| --- | --- |
| `water_plant.json` | Register map: two units, 28 tags, six simulation patterns |
| `water_plant.policy.json` | Policy: allow list, deny pattern, limits, three interlocks, rate limit, lockout file |
| `faults.json` | Four fault rules for the simulator: dropped reads, slow link, busy unit, corrupted input reads |
| `mcp/` | MCP client configuration snippets |

All paths below assume the repository root as the working directory.

## Run the plant

```bash
plcgate serve --config examples/water_plant.json --port 15020 --dynamics
```

Open another terminal:

```bash
plcgate read --target tcp://127.0.0.1:15020 --area input --address 0 --count 4
plcgate scan --host 127.0.0.1 --port 15020 --start 1 --end 4
plcgate conformance --host 127.0.0.1 --port 15020
```

Unit 1 tags start at input 0 (`tank_level`), unit 2 tags at input 0
(`ph_value`), so pass `--unit 2` to read the dosing skid.

## Run the bridge and break the policy

```bash
plcgate mcp --config examples/water_plant.json \
            --target tcp://127.0.0.1:15020 \
            --policy examples/water_plant.policy.json \
            --audit audit.jsonl \
            --lockout-file lockout.flag
```

Then, from an MCP client:

1. `plc_read_tags` with `tank_level`, `inlet_valve`, `emergency_stop`.
2. `plc_write_tag` `pump1_run=true`. It is refused: the inlet valve is closed.
3. `plc_write_tag` `inlet_valve=true`. The result is `confirmation_required`.
   Retry with `confirm: true` and the returned token. It writes.
4. `plc_write_tag` `pump1_run=true` again. Now the interlock holds, so you get
   a confirmation ticket. Approve it, the pump starts.
5. `plc_write_tag` `pump1_reset=true`. Refused with `tag_denied`: the deny
   pattern `*_reset` wins.
6. `plc_write_tag` `level_setpoint=9.0`. Refused with `value_out_of_range`.
7. `plc_emergency_stop` with a reason. Every write is now refused with
   `lockout_active`. Clear it from the shell:
   `plcgate lockout clear --path lockout.flag`.
8. `plc_audit_verify`. The chain is intact and the entries tell the whole story.
9. Edit `audit.jsonl` with a text editor, then `plcgate audit verify --path
   audit.jsonl`. It names the entry you changed.

## See the faults

```bash
plcgate serve --config examples/water_plant.json --port 15021 \
              --faults examples/faults.json --seed 20261208
```

With seed 20261208 the run is reproducible. About 5% of FC03 reads are dropped
and will time out, 3% are delayed by 25 ms, every 20th FC16 to unit 2 gets a
`SERVER_DEVICE_BUSY` exception, and 1% of FC04 reads come back corrupted.

Watch a client survive it:

```bash
plcgate read --target tcp://127.0.0.1:15021 --area input --address 0 --count 8
```

Try the same command a few times. Some calls raise a transport timeout or a
protocol error. That is the point: your integration should handle it.

## No hardware at all

```bash
plcgate mcp --config examples/water_plant.json --simulate --dynamics \
            --policy examples/water_plant.policy.json --audit audit.jsonl
```

The bridge keeps its own registers in memory. Nothing listens on a port.

## MCP client snippets

`mcp/claude-desktop.json` and `mcp/cursor.json` are drop-in starts. Replace
`/absolute/path/to/plcgate` with the real path on your machine; MCP clients do
not expand relative paths reliably.
