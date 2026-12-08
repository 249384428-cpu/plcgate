# Register maps, tags and scaling

A register map turns raw Modbus addresses into named engineering values. It is
the only place that knows that holding register 100 holds the level setpoint in
centimetres, and it is what lets a policy talk about `level_setpoint` instead of
`holding[100]`.

Maps are JSON by default. YAML works when PyYAML is installed
(`pip install 'plcgate[yaml]'`), but the examples and the tests use JSON so the
package stays dependency free.

```bash
plcgate tags --config examples/water_plant.json      # human readable table
plcgate tags --config examples/water_plant.json --json
```

## Top level

```json
{
  "id": "water-plant",
  "name": "Hainan demo water plant",
  "description": "Two Modbus TCP slaves",
  "target": "tcp://127.0.0.1:15020",
  "units": [ ... ],
  "simulation": { ... }
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | yes | Device id used by the policy file, the MCP tools and the audit log |
| `name` | no | Human label, defaults to `id` |
| `description` | no | Free text, shown by `plc_list_devices` |
| `target` | no | Default endpoint, e.g. `tcp://192.168.0.10:502`. `--target` overrides it |
| `units` | yes | One entry per Modbus unit id (slave address) |
| `simulation` | no | Signal patterns used by `plcgate serve --dynamics` |

## Unit

```json
{
  "id": 1,
  "name": "Intake pump station",
  "sizes": { "coil": 64, "discrete": 64, "holding": 512, "input": 512 },
  "tags": [ ... ]
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | no | Unit id 0..255, defaults to the 1-based position in the list |
| `name` | no | Human label |
| `sizes` | no | Address space per area, defaults to 10000 each |
| `tags` | yes | Non-empty list of tags |

`id` must be unique across the device. Two `--config` files in one simulator
must not define the same unit id, because a Modbus TCP server answers by unit
id alone.

Each tag address plus its width has to fit inside `sizes`. Loading fails with a
message that names the area and the required size, instead of silently
answering out-of-range later.

## Tag

```json
{
  "name": "level_setpoint",
  "area": "holding",
  "address": 100,
  "type": "uint16",
  "scale": 0.01,
  "offset": 0.0,
  "unit": "m",
  "description": "Tank level target",
  "writable": true,
  "min": 0.5,
  "max": 6.0,
  "word_order": "big"
}
```

| Field | Required | Default | Meaning |
| --- | --- | --- | --- |
| `name` | yes | | Unique per unit, `[A-Za-z0-9_.:-]{1,64}` |
| `area` | no | `holding` | `coil`, `discrete`, `holding`, `input` |
| `address` | yes | | Zero-based protocol address, 0..65535 |
| `type` | no | `bool` for bit areas, `uint16` otherwise | See the type table |
| `scale` | no | `1.0` | Multiplier, must not be zero |
| `offset` | no | `0.0` | Added after scaling |
| `unit` | no | `""` | Engineering unit shown to the agent |
| `description` | no | `""` | Free text |
| `writable` | no | `true` for coil/holding | Bit areas `discrete` and `input` can never be writable |
| `min`, `max` | no | none | Engineering value limits enforced when encoding |
| `word_order` | no | `big` | `big` or `little`, only for 32-bit types |

**Addresses are protocol addresses.** `holding 100` is what goes into the PDU,
which some vendors document as `40101`. Convert before writing the map, the
tool will not guess.

### Types

| `type` | Words | Range | Notes |
| --- | --- | --- | --- |
| `bool` | 1 bit | 0/1 | Only for `coil` and `discrete` |
| `uint16` | 1 | 0..65535 | |
| `int16` | 1 | -32768..32767 | Two's complement |
| `uint32` | 2 | 0..4294967295 | High word first by default |
| `int32` | 2 | -2147483648..2147483647 | Two's complement |
| `float32` | 2 | IEEE-754 single | High word first by default |

### Scaling

The engineering value is `raw * scale + offset`. Encoding is the inverse and it
is strict: if the requested value cannot be represented exactly with the given
scale, the write is refused instead of rounded.

```
tag:  level_setpoint, holding[100], uint16, scale 0.01, unit m
raw  420      ->  value 4.2 m
value 4.2     ->  raw [420]
value 4.25    ->  refused: not representable with scale 0.01
```

That strictness is deliberate. A silently rounded setpoint is a setpoint the
operator did not ask for.

### 32-bit word order

Most PLCs put the high word at the lower address. Some meters and older drives
do the opposite. `word_order: "little"` swaps the two words on read and write:

```json
{ "name": "energy_total", "area": "input", "address": 5, "type": "uint32" }
{ "name": "flow_raw", "area": "input", "address": 9, "type": "uint32", "word_order": "little" }
```

`float32` uses the same switch for the two words that make up the IEEE-754
value.

## Simulation block

Used by `plcgate serve --dynamics`, and by `plcgate mcp --simulate --dynamics`.
Registers are written with the raw integer value of the pattern, so apply the
scale to `min` and `max` yourself when the tag has one.

```json
{
  "simulation": {
    "interval_ms": 500,
    "patterns": [
      { "unit": 1, "area": "input", "address": 0, "kind": "sine",
        "min": 250, "max": 550, "period_s": 300 },
      { "unit": 1, "area": "input", "address": 3, "kind": "triangle",
        "min": 0, "max": 800, "period_s": 120 },
      { "unit": 2, "area": "input", "address": 1, "kind": "random_walk",
        "min": 20, "max": 200, "step": 8 }
    ]
  }
}
```

| Field | Meaning |
| --- | --- |
| `kind` | `sine`, `triangle`, `square`, `sawtooth`, `random_walk` |
| `min`, `max` | Raw register range, clamped to 0..65535 |
| `period_s` | Cycle length for the deterministic kinds |
| `phase` | Offset inside the cycle, 0..1 |
| `step` | Maximum change per update for `random_walk` |
| `unit` | Unit id, defaults to the lowest unit in the map |

Patterns only drive `holding` and `input`. Coils are left alone so a test can
control them.

## Validation rules

Loading a map fails fast with a `ConfigError` that names the file, unit and tag
when:

- `id` is missing or not a string
- `units` is missing, empty or has duplicate ids
- `tags` is missing, empty or has duplicate names
- a tag address is outside 0..65535
- a tag does not fit inside its area's `sizes`
- a bit area is given a non-boolean type, or `writable: true`
- a register area is given `bool`
- `scale` is zero
- `min > max`

## Complete example

[`examples/water_plant.json`](../examples/water_plant.json) has two units, 28
tags, all six types, and six simulation patterns. Load it and print the table:

```bash
plcgate tags --config examples/water_plant.json
```

```
water-plant: Hainan demo water plant (28 tags)
  unit 1 Intake pump station
    pump1_run                coil[0] bool  (rw) Pump 1 contactor
    ...
    level_setpoint           holding[100] uint16 x0.01 m (rw) Tank level target
    tank_level               input[0] uint16 x0.01 m (ro)
    energy_total             input[5] uint32 kWh (ro)
    water_temperature        input[7] float32 C (ro)
```
