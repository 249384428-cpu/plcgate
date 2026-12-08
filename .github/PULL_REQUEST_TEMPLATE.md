## What changed

<!-- One paragraph. What behaviour is different after this PR? -->

## Why

<!-- The problem this solves. Link the issue if there is one. -->

## How it was verified

- [ ] `python -m unittest discover -s tests`
- [ ] `python -m pytest -q`
- [ ] `ruff check src tests`
- [ ] `python -m plcgate demo` reports 0 failures

<!-- Paste the relevant output or the new test names. -->

## Contract changes

- [ ] Policy schema changed (documented in `docs/policy.md`)
- [ ] Audit record format changed
- [ ] Register map schema changed
- [ ] MCP tool schema changed
- [ ] None of the above

## Safety

- [ ] This does not make the default policy more permissive
- [ ] Writes still fail closed when a check cannot be evaluated
- [ ] I did not test against a live plant
