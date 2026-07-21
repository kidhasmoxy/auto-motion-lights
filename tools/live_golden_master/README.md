# Live golden-master evidence harness

This runner executes private mappings for the paired experiments and proof
obligations in `tests/golden_master/cases.json`. The source-aware public feature
denominator lives in `tests/golden_master/feature_inventory.json`; counts are
computed from those files rather than used as a completeness claim. The catalog
describes what must be proved and is not executable until its private,
environment-specific mappings are completed. The runner never edits the catalog.
Each run creates a private bundle containing a catalog hash and
snapshot, a redacted manifest snapshot, one append-only JSONL transport trace
per case, one case comparison report per case, and a run summary. The summary
records SHA-256 hashes for every raw trace and case report.

The proof gate is deliberately strict. A row is `proven` only when:

1. capture starts for Home Assistant and Hubitat;
2. every configured setup step succeeds;
3. every declared stimulus performs a meaningful action on both systems;
4. paired stimulus dispatch stays within its configured skew limit;
5. both systems have successful observations;
6. every catalog `PASS iff` criterion has at least one assertion that
   directly compares retained Home Assistant evidence with retained Hubitat
   evidence, or asserts the harness's explicitly paired stimulus timing; and
7. every criterion tagged as a literal invariant also has a retained assertion
   against that literal from each system; and
8. every linked assertion passes.

A mapping that is absent, disabled, partial, errored, or merely contains a true
literal assertion remains `unproven`. An assertion evaluation error also remains
`unproven`; only a complete, valid comparison with a behavioral mismatch is
`failed`. `full_catalog_proven` can be true only when one run selects and proves
the entire catalog. Separate unilateral assertions (for example, Home Assistant
equals `on` plus Hubitat equals `on`) cannot establish pairing for a criterion.

## Quick start

The repository already ignores `.secrets/`. Generate a non-overwriting skeleton
that includes all catalog cases as disabled mappings. Disabled skeletons still
undergo structural and credential-safety validation, but do not need assertions
until they are deliberately completed and enabled:

```powershell
python -m tools.live_golden_master init `
  --ha-url https://home-assistant.example.invalid `
  --hubitat-url http://hubitat.example.invalid
```

Put the Home Assistant long-lived access token in
`.secrets/ha_token.txt` and the Hubitat Maker API token in
`.secrets/hubitat_token.txt`. Tokens must contain only the token value. Inline
tokens, authorization headers, cookie values, URL credentials, and
credential-bearing URL query strings are rejected before any connection is
opened. Private hooks may reference additional secrets only through `*_file`
path fields; file contents are never copied to an evidence bundle.

Edit `.secrets/golden-master-manifest.json` to supply private device/entity
bindings, actions, observations, and assertions. Enable a row only when its
mapping is complete. Then validate and run:

```powershell
python -m tools.live_golden_master validate
python -m tools.live_golden_master run --case GM-P0-01
python -m tools.live_golden_master run --priority P0
python -m tools.live_golden_master run --require-full-catalog
```

The run command exits with status 2 when a selected row is failed or unproven.
`--require-full-catalog` also rejects successful subsets.

## Manifest steps

Every step requires a unique `id` and `op`. Built-in operations are:

- Home Assistant: `ha_service`, `ha_event`, `ha_state`, `ha_set_state`, `ha_ws`,
  and generic `http`.
- Hubitat: `hubitat_command`, `hubitat_device`, and generic `http`.
- Either adapter: `wait` (never counts as a meaningful stimulus).

A generic `http` step counts as a stimulus only for a mutating HTTP method. If
a real command endpoint intentionally uses GET, set `meaningful: true` on that
step; ordinary GET probes cannot accidentally satisfy the paired-stimulus gate.

`hubitat_command` and `hubitat_device` use the configured Maker API app ID and
token. Home Assistant capture uses `/api/websocket`; Hubitat capture uses the
configured event socket. Every REST request/response, WebSocket message, action,
observation, exception, and verdict gets both a UTC timestamp and monotonic
run-relative time.

Bindings keep lab identifiers out of the case structure. `${lights.primary}`
is expanded from the merged top-level and per-case `bindings`. `aliases` maps
system-specific identifiers to common logical names during assertion operand
normalization.

Assertions link to a zero-based catalog criterion and use JSON Pointers
into the current run context. The roots are `/systems`, `/records`, and
`/execution`. Every assertion's left operand must reference retained live
evidence; a literal-versus-literal tautology is rejected during manifest
validation. Every enabled criterion needs a single binary assertion whose
opposite operands select `home_assistant` and `hubitat`, or an assertion on the
derived `/execution/stimulus_timing/{stimulus_id}/observed_skew_ms` or
`/within_limit` value. Combining separate one-system assertions does not meet
this requirement.

Cases may list `literal_invariant_criteria`. An enabled mapping for each listed
index must include both the direct paired comparison above and separate retained
Home Assistant and Hubitat assertions against the required literal. This prevents
equal-but-wrong traces from satisfying an absolute zero-command, fixed-state, or
isolation invariant.

The `reviewed` operator is supplemental evidence and never establishes paired
proof by itself. Its resolved review mapping must contain a nonempty
`evidence_refs` list of JSON Pointers. Every pointer must dereference to a
nonempty retained artifact and the referenced artifacts must collectively cover
both systems. Review metadata must also contain `reviewed: true`, `pass: true`,
a reviewer, and a review timestamp.

Operands can filter a list with `where`, extract fields with `pluck`, and apply
`canonicalize`, `lower`, `number`, `sort`, or `unique` transforms. Supported
operators are validated by the CLI; examples include `equals`,
`ordered_equals`, `unordered_equals`, `subset`, `contains`, `length_equals`,
`numeric_within`, `delta_lte_ms`, and `sequence_numeric_within`.

Example assertion:

```json
{
  "id": "same_command_order",
  "criterion": 0,
  "operator": "ordered_equals",
  "left": {
    "path": "/records",
    "where": {
      "system": "home_assistant",
      "kind": "websocket_in",
      "payload.type": "event"
    },
    "pluck": "payload.event.data.entity_id",
    "transforms": ["canonicalize"]
  },
  "right": {
    "path": "/records",
    "where": {"system": "hubitat", "kind": "websocket_in"},
    "pluck": "payload.deviceId",
    "transforms": ["canonicalize"]
  }
}
```

## Private adapter hooks

Some criteria need instrumentation that Maker API and the event socket do not
expose, such as an exact downstream command log or authenticated Hubitat app UI
state. Keep that code private and gitignored, then pass it explicitly with
`--hook-module .secrets/golden_master_hooks.py`.

The module must expose `register_hooks(registry)`. Hooks are async, receive the
system adapter and expanded step, and return a JSON-serializable mapping. They
can use `await adapter.request(...)` for an authenticated, automatically
recorded HTTP request. Additional credentials should be loaded with
`adapter.read_secret_file(step["cookie_file"])`; this registers their contents
with the recorder so they are redacted from results and errors. Return
`meaningful: true` only for a real stimulus:

```python
async def read_command_probe(adapter, step):
    result = await adapter.request("GET", step["path"])
    return {**result, "probe": result.get("body")}


def register_hooks(registry):
    registry.register("hubitat", "command_probe", read_command_probe)
```

Hook code is arbitrary local Python and is loaded only when explicitly named on
the command line. Hook outputs are recorded and compared by the same proof gate.

## Current structural limits

- UI internals, app-private state, radio-level behavior, and controlled-clock
  experiments require private hooks or external instrumentation; the public
  repository intentionally contains neither credentials nor house-specific
  bindings.
- Capture reconnection across a full platform reboot is not built into the
  runner. Restart cases therefore use Hubitat app reinitialize and Home
  Assistant config-entry reload unless disposable restart instrumentation is
  supplied privately.
- The manifest pins the catalog SHA-256. Any catalog criterion change requires
  regenerating or deliberately migrating the private manifest before a run.
- A generated skeleton begins with every case disabled. Until mappings are
  enabled and real paired evidence is captured, the defensible live result is
  that no catalog case is proven.
