# Policy reference

The policy file is the contract between the engineer who owns the plant and the
agent that talks to it. It is JSON, it is loaded once at start-up, and it fails
closed: a device with no entry is read-only, a tag that is not named in the
allow list is refused.

```bash
plcgate mcp --config examples/water_plant.json \
            --policy examples/water_plant.policy.json \
            --audit audit.jsonl \
            --lockout-file lockout.flag
```

Without `--policy` the bridge uses `PolicyDocument.default()`: every read is
allowed, every write is refused with `tag_not_allowlisted`. That is the right
default for bringing a bridge up before the policy is written.

## Top level

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `version` | number | `1` | Accepted and ignored, reserved for migrations |
| `mode` | string | `enforce` | `enforce`, `dry-run` or `monitor` |
| `audit.reads` | bool | `false` | Record allowed reads as well as writes |
| `lockout_file` | string | none | Path of the emergency stop flag, relative to the working directory |
| `devices` | object | required | Keyed by device id from the register map, plus optional `"*"` fallback |

## Device entry

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `units` | list of ints | all units | Unit ids the agent may touch |
| `read` | object | see below | Read restrictions |
| `write` | object | deny everything | Write restrictions |
| `interlocks` | list | empty | Conditions read live from the device before a write |

### `read`

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `areas` | list | all four | Subset of `coil`, `discrete`, `holding`, `input` |
| `max_count` | int | `125` | Maximum words in one raw read |
| `max_tags` | int | `64` | Maximum tags in one `plc_read_tags` call |

Reads stay allowed while a lockout is active. An operator who has tripped the
stop still needs to see the plant.

### `write`

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `allow` | list of globs | empty (deny all) | Tag names the agent may write |
| `deny` | list of globs | empty | Checked before `allow`, wins on overlap |
| `require_confirm` | bool | `true` | Require a two-phase confirmation token |
| `max_registers` | int | `123` | Registers one write may span |
| `rate_limit` | object | none | `{"count": 5, "per_seconds": 30}` per tag |
| `limits` | object | none | Per-tag or per-glob value limits |

Globs use `fnmatch` semantics (`pump*`, `*_reset`). Matching is
case-sensitive.

`limits` accepts:

```json
{
  "level_setpoint": { "min": 0.5, "max": 6.0 },
  "dose_mode": { "values": [0, 1, 2] }
}
```

`min` and `max` are compared against the engineering value, the same value the
agent passes in. `values` is an exact membership test and accepts booleans as
well as numbers. If both are present, `values` runs first.

### `interlocks`

```json
{
  "writing": ["pump1_run", "pump2_run"],
  "require_tag": "inlet_valve",
  "op": "equals",
  "value": true,
  "message": "open the inlet valve before starting a pump"
}
```

| Field | Meaning |
| --- | --- |
| `writing` | Tag name or list of globs this interlock applies to |
| `require_tag` | Tag whose current value is the condition. It does not have to be writable |
| `op` | `equals`, `not_equals`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in` |
| `value` | Right hand side. For `in` and `not_in`, a list |
| `message` | Appended to the refusal so the agent can tell the operator what to do |

Interlocks are read from the device at decision time. A read failure is not
"probably fine": the write is refused with `interlock_unreadable`.

You can write `{"require": {"tag": "inlet_valve", "equals": true}}` instead of
the flat form if you prefer.

## Check order

Every write walks this list and stops at the first failure. The refusal carries
the failed check with `ok: false`, so an agent can explain itself and an
engineer can see which rule fired.

| # | Check | Failure code |
| --- | --- | --- |
| 1 | Device has a policy entry | `device_not_configured` |
| 2 | Unit is allowed | `unit_not_allowed` |
| 3 | Tag exists in the map | `unknown_tag` |
| 4 | Lockout flag is absent | `lockout_active` |
| 5 | Tag lives in a writable area | `tag_read_only` |
| 6 | Tag does not match `deny` | `tag_denied` |
| 7 | Tag matches `allow` | `tag_not_allowlisted` |
| 8 | Value encodes with the tag's scale and range | `invalid_value` |
| 9 | Value is inside the policy limits | `value_out_of_range` |
| 10 | Interlocks hold | `interlock_failed` or `interlock_unreadable` |
| 11 | Register budget is enough | `register_budget` |
| 12 | Mode is not dry-run | returns `dry_run`, no write |
| 13 | Confirmation token is present, unexpired and matches | `confirmation_required` or `invalid_confirmation` |
| 14 | Rate limit has room | `rate_limited` |

Mode handling sits at step 12 on purpose: dry-run tells you whether a write
would pass every rule, including interlocks, without needing a token.

## Modes

| Mode | Writes that pass policy | Writes that fail policy | Use it for |
| --- | --- | --- | --- |
| `enforce` | executed | refused | Production |
| `dry-run` | **not** executed, reported as `dry_run` | refused | Bringing up a new map, checking limits |
| `monitor` | executed, reported as `monitored` | **executed**, reported as `monitored` | Commissioning only |

> **Warning:** monitor mode executes writes that policy would deny. It is
> designed for a few minutes of commissioning with an engineer watching. The
> audit entries say `monitor_mode` so the decision is visible afterwards.

## Two-phase confirmation

With `require_confirm: true`, the first call does not write. It returns:

```json
{
  "status": "confirmation_required",
  "allowed": false,
  "code": "confirmation_required",
  "confirm": {
    "token": "v1.1796698349.8e4e3e10b1a8e2bde65912f196b404a9",
    "expires_at": 1796698349,
    "instructions": "Ask the operator to approve this exact write, ..."
  },
  "preview": { "tag": "level_setpoint", "value": 4.5, "before": 4.2, "words": [450] }
}
```

The retry must carry both `confirm: true` and `confirm_token`. The token is an
HMAC over device id, unit id, tag name, value, actor and expiry, signed with a
random key generated when the process starts. Consequences:

- a token for `4.5` cannot be used for `5.5`
- a token for one tag cannot be used for another
- the key dies with the process, so old tokens are useless after a restart
- the default lifetime is 120 seconds (`PolicyEngine(confirm_ttl=...)`)

The boolean `confirm` flag alone is not enough. An agent that sets it without a
token gets another `confirmation_required`.

## Rate limits

`rate_limit` is a sliding window per `(unit, tag)`. It is consumed only when a
write actually executes, so confirmations, denials and dry-runs do not eat the
budget. When the window is full the refusal includes `retry_after` seconds.

The limiter lives in memory. Restarting the bridge resets the windows.

## Emergency lockout

```bash
plcgate lockout set --path lockout.flag --reason "fire drill"
plcgate lockout status --path lockout.flag
plcgate lockout clear --path lockout.flag
```

The flag is a file whose content is the reason. While it exists, every write is
refused with `lockout_active`. The MCP tool `plc_emergency_stop` can create the
flag; nothing in the MCP surface can remove it, by design. The agent can stop
the plant, only an operator can restart it.

## Denial shape

A refusal is an ordinary tool result with `isError: true` and a structured
decision:

```json
{
  "decision": {
    "action": "write",
    "allowed": false,
    "status": "deny",
    "code": "interlock_failed",
    "message": "inlet_valve is False, expected equals True: open the inlet valve",
    "checks": [
      { "check": "device_configured", "ok": true },
      { "check": "unit_allowed", "ok": true },
      { "check": "tag_writable", "ok": true },
      { "check": "not_denied", "ok": true },
      { "check": "allow_listed", "ok": true },
      { "check": "value_encodable", "ok": true },
      { "check": "value_limits", "ok": true },
      { "check": "interlocks", "ok": false, "detail": "inlet_valve is False, expected equals True" }
    ]
  }
}
```

The same structure appears in the audit log, minus the checks, plus the before
and after values when a write happened.

## Precedence between device entries

An exact device id wins over `"*"`. Within a device, `deny` wins over `allow`.
An interlock applies if any of its `writing` patterns match the tag. There is
no inheritance between entries.

## A complete example

[`examples/water_plant.policy.json`](../examples/water_plant.policy.json) has
three interlocks, a deny pattern for reset coils, a five-per-thirty-seconds
rate limit, and limits for the level, pressure, speed and dosing setpoints.
