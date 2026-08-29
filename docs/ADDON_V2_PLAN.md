# Auto Motion Lights v2: add-on parity plan

Status: guarded command pilot ready for a supervised local test; full parity work
remains in progress. This document does not authorize production installation or
a production replacement of the existing `room_lighting` integration.

## Implementation checkpoint (2026-08-29)

Several inert vertical slices now exist beside v0.4.0:

- a new `auto_motion_lights` integration with one root workspace and native
  selector-first rule subentries, including native reconfiguration of an existing
  rule;
- a read-only, capability/area/name-filtered catalog that retains invalid prior
  selections, fully removed registry IDs, and cross-rule output conflicts in a
  repair lane;
- an explicit provenance contract that never guesses missing Home Assistant
  context is a physical interaction;
- revisioned, validated rule create/update/delete APIs backed only by Home
  Assistant config subentries;
- a pure virtual-clock reducer covering the first motion/contact/presence/switch
  edges plus activation delay, first/last elapsed Turn Off, any-motion inactivity,
  all-motion stays, motion blockers, do-not-activate vacancy cleanup, scoped
  state-on Turn Off blockers, and all-off logical-state reconciliation; accepted
  operation ordering and terminal timer cleanup are deterministic; simulator-only
  App Pause and independent Activation/Turn-Off latches gate ordinary events and
  due timers without replay; provenance-aware manual-off lockout and per-light
  manual-level override state now model known edges, configured Activation-level
  tolerance, motion-source blocking, manual-on reset, accepted terminal Turn Off,
  and explicit all-off reconciliation, while source scope, pending-work behavior,
  timer collisions, and repeated-delay policies remain explicitly provisional in
  traces;
- passive native `state_changed` handling over only reducer-supported entities plus
  a keyed `state_reported` listener over selected illuminance sensors, with cold
  startup truth seeding, strict brightness/lux conversion, conservative Home
  Assistant context provenance, independent per-rule runtime state, and a bounded
  recent-event history plus generation-guarded, per-rule Home Assistant wake-ups
  that autonomously advance shadow deadlines without calling services;
- a private, atomic, per-entry runtime-schema checkpoint that restores only exact
  rule/revision matches, persists allowlisted logical/latch/timer continuity with
  absolute UTC deadlines, reseeds current entity truth, and fails cold per rule;
- a separate runtime-only command-pilot bridge that leaves reducer proposals
  inert, defaults unarmed, accepts one exact rule/revision/name for at most 15
  minutes, rejects overlapping or unavailable outputs, supports only lights,
  switches, and input booleans, serializes calls, respects per-device Force versus
  already-matching state, tracks only exact command-context or parent-context
  reports as controller-originated, enforces its deadline at dispatch as well as
  by timer, and disarms/quiesces on failure, unload, reload, restart, expiry, or
  operator request;
- an authenticated simulator that accepts either one event or a bounded timeline of
  events, simulator-only control changes, and clock advances, while always
  suppressing effects;
- an admin-only ingress add-on with filtered selectors, Act/Off/Force roles,
  provenance policies, vacancy and partial-off controls, stateful-device blocker
  and all-off selectors, per-light Activation levels, a filtered revision-bound
  direct-input picker for Home Assistant-enumerated Lutron Caseta and Z-Wave JS
  scene gestures that are resolved and revalidated server-side, lossless
  preservation of advanced trigger structures, inline exact-name deletion, repair
  warnings, friendly entity labels, and plain-language single-event and timeline
  results with visible runtime-gate and manual-control state, plus a manually
  refreshed recent real-event shadow view with no polling and a persistent red,
  administrator-only Command Pilot panel using one-use challenges, exact-name and
  revision confirmation, three acknowledgements, expiry/count/error status, and
  immediate Disarm;
- defense-in-depth verification of the actual ingress user's admin status, plus a
  pinned multi-architecture image with the required Home Assistant app labels;
- 811 passing repository tests plus 6 passing subtests, 25 passing add-on proxy
  tests, clean Ruff checks, a rebuilt container smoke test, and hands-on browser
  passes of create, validate, edit,
  per-light Activation-level save round trips, physical-versus-dashboard manual-off
  handling, physical manual-brightness timeline blocking, delayed timeline replay,
  mismatched-delete rejection, exact-name deletion, illuminance-threshold load and
  draft round trips, and manually refreshed live-event rendering, rule filtering,
  restart-continuity states, empty-state handling, no-polling behavior, and the
  area-to-device-to-gesture direct-input validate/save/reload path followed by a
  one-request pilot arm, an armed state with emergency Disarm available, and a
  one-request disarm, with zero browser errors and no raw trigger configuration
  exposed by the picker contract.

This checkpoint is not parity completion. The 111-feature inventory and 74 paired
golden-master cases remain the release contract. The reducer now exercises bounded
local shadow obligations from GM-P0-11 through GM-P0-16, GM-P0-18, GM-P0-19,
and GM-P0-21 in addition to the initial edge/provenance slice. It also models the
local rejection and independence portions of GM-P0-09, GM-P0-17, GM-P0-22,
GM-P0-23, and GM-P0-25. GM-P0-22 does not yet model profile-change reset because
profiles do not exist in v2, and GM-P0-23's motion-only Turn Off source mask is a
local-source contract awaiting paired proof.
Several cases remain partial, including GM-P0-09, GM-P0-15, GM-P0-17, GM-P0-20,
GM-P0-22, GM-P0-23, GM-P0-25, and the indicator-side effects of GM-P0-21; every
paired evidence bundle remains unproven.
Production enablement remains disabled. The bounded pilot bridge can issue commands
only while one rule is explicitly and ephemerally armed; it is a device-validation
tool, not a production enablement or parity-completion gate.
Recent event history and live pause/disable gates intentionally reset on reload;
the private checkpoint preserves only allowlisted logical, latch, and timer
continuity.
It now uses a filtered in-process `state_reported` listener for selected
illuminance sensors and records strict numeric observations. Configured readings
strictly below the Activation threshold or strictly above the Turn Off threshold
form independent means for changed and repeated reports; equality and repeated
report policy remain explicitly provisional pending paired evidence.
Static `event` and `device` custom triggers now attach in-process and create direct
shadow Activation or Turn Off inputs. State, numeric-state, time, sun, templated,
and action-shaped trigger definitions fail closed in this bounded slice. Trigger
variables, contexts, and raw event/device payloads are not retained in history or
restart checkpoints. A dormant, exact entity-registry-owner
provenance adapter contract can accept a proof tied to the current
`state_changed` context, but no production adapter is registered yet. It performs
no time correlation or contextless inference, and does not affect
`state_reported` inputs. Consequently there is still no Z-Wave, Lutron, or other
integration-specific proof that a contextless device report was physical.
Generic user and parent contexts also remain source-unproven causality hints.
Z-Wave Central Scene/Scene Activation and Lutron keypad/Pico reports are supported
only through Home Assistant's validated static event/device trigger shapes. They
describe direct button gestures, but do not prove that a later light or switch state
update came from that gesture. Direct-input support remains separate from
state-change provenance and never uses timing correlation.

## Decision

Build v2 from scratch as a hybrid Home Assistant product:

- a small custom integration is authoritative for configuration, the deterministic
  room state machines, Home Assistant event and timer subscriptions, service calls,
  native entities, and restart continuity;
- a Supervisor add-on provides the Hubitat-style ingress workspace, API-driven
  device and event browser, imports, simulation, trace inspection, and bulk editing;
- the add-on is never in the real-time lighting path, so stopping or upgrading it
  cannot stop motion lighting;
- the existing v0.4.0 implementation remains unchanged beside v2 until migration is
  proven and accepted.

An add-on-only implementation is rejected. It would have to reproduce Home
Assistant's selector, registry, scheduling, context, and reconnect behavior, cannot
create native entities by itself, and is unable to consume every internal event
needed by the current parity contract. In the repository's pinned Home Assistant
2026.6.4 environment, for example, `state_reported` listeners require an in-process
entity filter; the generic WebSocket event subscription cannot install that filter.
Repeated same-value illuminance reports are already part of the parity census.

## Target contract

The initial behavioral oracle is version-scoped:

- Hubitat platform `2.5.0.159`;
- Room Lighting child app `1.2.3`, dated `2025-06-26`;
- legacy Motion Lighting `1.6.5` for the inspected import shapes;
- Home Assistant version and each device integration/firmware version recorded in
  every paired evidence run.

The existing census is retained as evidence, not reused as runtime architecture:

- 111 source-mapped Hubitat features;
- 74 paired golden-master scenarios;
- all current paired cases are `unproven`; the pre-v2 baseline had 495 passing
  local tests and 6 passing subtests.

"100% parity" means every source feature for the declared Hubitat version is mapped
and every applicable paired assertion is proven on the declared Home Assistant
support matrix. It does not mean a similar final light state, a passing unit suite,
or compatibility with behavior introduced by an unspecified later Hubitat version.

## Architecture

```text
Home Assistant browser
  |
  +-- Native config/subentry flows
  |     entity, device, target, condition, and trigger selectors
  |
  +-- Auto Motion Lights add-on ingress
        room matrix, imports, simulation, traces, bulk editing
        |
        | authenticated add-on backend; never expose SUPERVISOR_TOKEN
        v
Home Assistant Core API
        |
        | versioned auto_motion_lights/* read/simulation endpoints
        v
Auto Motion Lights custom integration (authoritative)
  +-- one root config entry
  +-- one room config subentry per rule
  +-- normalized registry and trigger catalog
  +-- deterministic room reducers and scheduler adapters
  +-- application-wide command provenance and serialization
  +-- native activator, pause, status, test, capture, and transition entities
  +-- config-entry storage plus sparse restart-continuity snapshots
        |
        v
Home Assistant event helpers, registries, services, and device integrations
```

### Source of truth

- Root config entry: application schema and global compatibility information.
- Room subentries: authoritative normalized room configuration and stable room ID.
- Integration storage: only runtime state that must survive restart, including
  latches, snapshots, absolute deadlines, and resumable transitions.
- Add-on `/data`: drafts, UI preferences, import staging, and cached diagnostics.
  It must not contain a second authoritative copy of room rules.
- Golden-master bundles: append-only, versioned, redacted evidence outside runtime
  configuration.

All writes use a schema version, room revision, optimistic concurrency check,
server-side validation, and atomic reload-or-rollback transaction.

### Device and event selection

The integration exposes a stable, normalized catalog to the add-on rather than
making the add-on depend on private frontend internals. It is built from Home
Assistant's supported area, device, entity, service, and device-automation APIs.

The UI must support:

- area-first browsing with searchable devices and entities;
- domain, device-class, capability, availability, and integration filters;
- controlled target selection with Act, Off, Force, Type, activation target, and
  preset-off target per profile;
- native Home Assistant trigger structures for device buttons, events, state,
  numeric-state, time, sun, and advanced triggers;
- native condition structures for advanced blockers, while retaining explicit
  Hubitat OR-blocker semantics;
- safe repair of renamed entity IDs by retaining registry identity and surfacing
  unresolved or replaced entities for review;
- orphan mode values and unavailable entities without silently deleting them;
- preview and diff before a selector change can arm a room.

Raw JSON may remain as an expert import/export and diagnostics surface, but no
catalogued Hubitat feature may require hand-authoring JSON in normal setup.

### Runtime model

Each room is an actor-like state machine with a pure reducer:

```text
(normalized room config, persisted room state, canonical input event)
  -> (new room state, ordered effects, decision trace)
```

The reducer does not call Home Assistant directly. Adapters resolve entity state,
schedule absolute deadlines, perform service calls, and feed results back as
canonical events. A virtual clock makes all timer boundaries replayable.

Required runtime properties:

- multiple activation and turn-off means are OR alternatives;
- conditions are blockers, never triggers;
- logical state, device state, indicator state, and activator state remain distinct;
- first/last activation deadlines, motion/contact stays, grace periods, and
  transitions persist across restart with explicit overdue policies;
- App Pause, activation latch, turn-off latch, manual-off lockout, and manual-level
  override remain independent;
- controller-origin commands are tagged and cannot recursively retrigger a room;
- shared devices use application-wide ordered command dispatch and visible conflict
  diagnostics, with no hidden room priority;
- unknown/unavailable inputs fail closed and recovery is observable;
- add-on disconnects have no effect on runtime behavior.

## Proposed repository layout

```text
addon/auto_motion_lights/
  config.yaml
  Dockerfile
  rootfs/
  backend/
  frontend/
custom_components/auto_motion_lights/
  config_flow.py
  engine/
  adapters/
  platforms/
  websocket_api.py
  diagnostics.py
contracts/
  feature_inventory.json
  golden_master_cases.json
  schemas/
tests_v2/
tools/live_golden_master/
repository.yaml
```

The v2 domain is `auto_motion_lights`, so it can coexist with the current
`room_lighting` domain during shadow comparison. Runtime code is newly implemented;
the existing census, scenario catalog, and evidence harness are preserved as the
independent contract and oracle.

## Implementation phases and gates

### Phase 0: freeze the oracle and rollback boundary

1. Create an annotated legacy tag for commit `656b0f7` and record hashes of the
   census, case catalog, and current export format.
2. Copy the contracts into a versioned, runtime-independent location without
   changing their proof status.
3. Record the actual Home Assistant installation type/version and the intended
   Hubitat oracle versions before choosing the v2 support floor.
4. Add an architecture decision record that rejects add-on-only runtime behavior.

Gate: the old component is reproducibly installable, its export is readable, and no
production configuration has changed.

### Phase 1: contract-first skeleton

1. Add the new domain, root entry, room subentry schema, pure engine package, and
   add-on repository skeleton.
2. Define versioned configuration, runtime snapshot, decision trace, and add-on API
   schemas.
3. Add CI for Python, frontend, Hassfest, add-on validation, schema compatibility,
   secret scanning, and multi-architecture container builds. Add HACS validation
   only after v2 has a one-integration release package.
4. Implement inert creation and shadow mode only; service effects are forbidden.

Gate: a room can be created, exported, imported, reloaded, and deleted without
issuing a device command.

### Phase 2: deterministic P0 engine

1. Implement the core state machine from the scenario obligations rather than
   translating the old controller line by line.
2. Add a virtual clock, event ordering, effect IDs, cancellation semantics, command
   provenance, and application-wide shared-device serialization.
3. Port the P0 cases into deterministic reducer and adapter tests, including burst,
   simultaneous, duplicate, unavailable, and restart boundaries.
4. Add property tests for illegal state combinations and duplicate effects.

Gate: all P0 local obligations pass, shadow traces are deterministic, and no effect
can escape a shadow room.

### Phase 3: native Home Assistant bridge

1. Implement config/subentry flows with native selectors and stable registry repair.
2. Implement in-process state-report, state-change, device-trigger, event, time, sun,
   and registry listeners with clean unload.
3. Create the activator facets and pause/status/test/capture/transition entities and
   translated Home Assistant actions.
4. Persist only necessary restart state; test reload, Core restart, stale snapshots,
   overdue timers, and interrupted transitions.
5. Expose admin-only, versioned WebSocket commands for catalog, validation, commit,
   simulation, import/export, and diagnostics.

Gate: stopping the future add-on has no effect on an already configured room, and a
Core restart reconstructs each declared pending-state case correctly.

### Phase 4: ingress add-on

1. Build an admin-only ingress UI with room list, progressive editor, mode/profile
   matrix, conditional fields, search, diffs, unsaved-draft protection, and explicit
   confirmation for arming or destructive scope changes.
2. Proxy Home Assistant API calls only through the backend. Never place
   `SUPERVISOR_TOKEN` or other bearer credentials in browser JavaScript, logs,
   exports, or diagnostics.
3. Request only `homeassistant_api: true`; keep protection mode and an AppArmor
   profile, and avoid host networking, writable host mounts, or elevated Supervisor
   roles unless a reviewed feature proves they are necessary.
4. Add simulation, timeline, decision/effect trace, configuration diff, and
   feature-to-test coverage views.

Gate: every catalogued configuration surface is selectable without raw JSON, a UI
failure cannot corrupt the active revision, and an add-on restart loses no active
automation behavior.

### Phase 5: extended parity and import

1. Implement P1/P2 profiles, schedules, capture, preset-off behavior, software and
   native transitions, activator overrides, indicator modes, buttons, arbitrary
   attributes, variables, covers, and Zigbee group adapters.
2. Import Hubitat Room Lighting and the observed Motion/Mode/Group/Scene/Transition
   shapes conservatively; unknown fields remain inert warnings.
3. Import current v0.4.0 room exports into paused v2 rooms with a field-by-field diff.
4. Add adapter-specific support declarations for physical/digital provenance,
   same-value reports, stateless buttons, and Zigbee multicast.

Gate: all 111 features have a source, implementation disposition, UI surface, local
contract, and paired evidence obligation; no unknown import field is guessed.

### Phase 6: paired golden master

1. Bind an isolated Hubitat room and an isolated Home Assistant room to equivalent
   devices or controlled test doubles.
2. Run all 74 cases with synchronized stimuli and retained raw events, timers,
   commands, parameters, state changes, diagnostics, and final state.
3. Repeat races, DST boundaries, restarts, transition intervention points, and
   driver-dependent cases across the declared support matrix.
4. Mark a case `Proven` only when every mapped direct cross-system assertion and
   literal invariant passes with reviewed evidence.

Gate: full-catalog proof succeeds for the versioned support matrix. Until then the
product may be a preview, but it must not claim 100% parity.

### Phase 7: household migration

1. Take and verify a full Home Assistant backup, v0.4.0 room exports, v2 exports,
   entity/device mappings, and the last successful evidence bundle.
2. Create paused v2 rooms and run them in command-free shadow mode beside the old
   controller through representative occupancy and edge cases.
3. Pilot one low-risk room while someone is present. Pause the old controller before
   enabling v2; never let both command the same room.
4. Compare traces, command parameters, latency, timers, manual overrides, and final
   state. Soak for a reviewed interval before expanding room by room.
5. Keep the old component installed and paused until every migrated room completes
   acceptance and the backup restore has been rehearsed.

## Rollback

### Per-room rollback

1. Pause the v2 room with the native emergency control.
2. Confirm no v2 effects or timers remain eligible to dispatch.
3. Resume the old room and perform one observed activation/turn-off cycle.
4. Preserve both traces for diagnosis; do not delete the v2 room.

### Product rollback

1. Pause all v2 rooms.
2. Stop or uninstall the add-on; this does not alter the old integration.
3. Disable the v2 config entry after pending work is proven inert.
4. Re-enable v0.4.0 or restore the verified full backup if registry/storage migration
   has occurred.

No migration step may delete old configuration, helpers, or evidence until the
explicit final decommission decision.

## Acceptance criteria

- Scope: the source inventory is complete for the pinned Hubitat target and every
  feature maps to at least one reviewed scenario.
- Behavior: all applicable golden-master cases are `Proven`, including command
  parameters/order, logical state, indicators, timers, cancellations, and failures.
- UI: normal setup exposes every catalogued choice through Home Assistant-backed
  selectors; renamed, unavailable, and unsupported selections are visible and safe.
- Resilience: add-on restart/outage does not affect lighting; integration reload and
  Core restart preserve every declared state/timer policy without duplicate effects.
- Concurrency: shared devices and simultaneous room events have deterministic,
  observable outcomes and never recurse.
- Safety: shadow mode emits zero service calls, new/imported rooms start paused, and
  only one controller can own a migrated room.
- Security: no long-lived token is required from the user, Supervisor credentials
  never reach the browser, exports are redacted, and protection mode remains enabled.
- Backup: full backup and per-room export restores are both executed and verified.
- Transport: any Zigbee Group Messaging parity claim includes packet evidence, not
  merely a Home Assistant group service call.
- Operations: a representative room completes the agreed occupied-home soak with no
  missed, duplicate, or unexplained commands before wider rollout.

## Review decisions

Before Phase 0 implementation, confirm:

1. The parity oracle is Hubitat Room Lighting `1.2.3` on platform `2.5.0.159`, with
   legacy Motion Lighting `1.6.5` supported for import.
2. The target installation is Home Assistant OS, so a Supervisor add-on is available.
3. The add-on is the primary management UI, while the integration remains the
   authoritative runtime and fallback configuration surface.
4. V2 is built beside v0.4.0 under the new `auto_motion_lights` domain.
5. No production install or live Hubitat experiment begins until a separate reviewed
   deployment/evidence plan names the lab devices and rollback owner.

## Home Assistant references

- [App communication with Home Assistant Core](https://developers.home-assistant.io/docs/apps/communication/)
- [App ingress](https://developers.home-assistant.io/docs/apps/presentation/#ingress)
- [App security](https://developers.home-assistant.io/docs/apps/security/)
- [App configuration and persistence](https://developers.home-assistant.io/docs/apps/configuration/)
- [Config flows and config subentries](https://developers.home-assistant.io/docs/core/integration/config_flow/)
- [Data-entry selectors](https://developers.home-assistant.io/docs/data_entry_flow_index/)
- [Selector types](https://www.home-assistant.io/docs/blueprint/selectors/)
- [Integration event helpers](https://developers.home-assistant.io/docs/integration_listen_events/)
- [Integration service actions](https://developers.home-assistant.io/docs/dev_101_services/)
- [WebSocket API](https://developers.home-assistant.io/docs/api/websocket/)
- [App repositories](https://developers.home-assistant.io/docs/apps/repository/)
- [Publishing app images](https://developers.home-assistant.io/docs/apps/publishing/)
