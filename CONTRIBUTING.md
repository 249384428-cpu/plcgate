# Contributing

Thanks for looking. This project is small on purpose: one Python package, no
runtime dependencies, one test command.

## Set up

```bash
git clone https://github.com/249384428-cpu/plcgate.git
cd plcgate
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"      # Windows
# .venv/bin/python -m pip install -e ".[dev]"        # Linux / macOS
```

## Before you push

```bash
python -m unittest discover -s tests     # no plugins needed
python -m pytest -q                      # same suite
ruff check src tests
python -m plcgate demo                   # end to end, should print 0 failures
```

CI runs the same commands on Python 3.10 to 3.13, on Ubuntu and Windows, and
fails below 80% coverage.

## What makes a good change

- **A test that fails first.** Bug fixes need a test that reproduces the bug.
- **A real protocol example.** If you touch the codec, add the frame bytes and
  say where they come from (a datasheet, a capture, the Modbus spec).
- **No new runtime dependencies.** The zero-dependency property is a feature.
  Open an issue before adding one.
- **No silent rounding, no silent clamping.** If a value or an address is wrong,
  raise with a clear message. Refusing is better than guessing.
- **Comments explain why.** The code already says what.

## Adding a policy field

1. Add the field with a safe default to `src/plcgate/policy/model.py`.
2. Validate it in the parser with a message that names the file and field.
3. Enforce it in `PolicyEngine._evaluate_write` in the documented order, or
   document where in the order it sits.
4. Add a check to the decision so the refusal explains itself.
5. Document it in `docs/policy.md` and add a test to `tests/test_policy.py`.

A field that defaults to "allow" needs a very good argument. The policy engine
fails closed.

## Adding a register map feature

Same idea, in `model.py`, `config.py`, `docs/register-maps.md` and
`tests/test_model.py`. Remember that both word orders and both 16-bit and
32-bit types are already in use.

## Adding a tool

Tools live in `src/plcgate/mcp/server.py`. Add the schema, the `_tool_*`
method, a test in `tests/test_mcp.py`, and a row in `docs/mcp-setup.md`. Keep
reads read-only and never add a tool that can clear a lockout.

## Style

- Python 3.10 compatible. `from __future__ import annotations` at the top.
- Line length 100, ruff with the configuration in `pyproject.toml`.
- Type hints on public functions.
- Tests use `unittest.TestCase` so the suite runs without pytest installed.

## Commit messages

Short imperative subject, then a body that says why:

```
Refuse writes when the interlock tag cannot be read

An unreadable interlock used to fall through as "condition not met but
continue". Treat it as a denial instead, with code interlock_unreadable.
```

## Pull requests

- One topic per PR.
- Describe the behaviour change and how you verified it.
- Note any change to the policy schema or the audit format. Both are contracts.
- If you changed the simulator, say which map and seed you tested with.

## Reporting bugs

Use the issue template and include the register map, the policy (redact
addresses if you must), the exact command and the full output. If the bug is a
security issue, follow [SECURITY.md](SECURITY.md) instead of opening an issue.
