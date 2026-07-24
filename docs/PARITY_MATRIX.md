# Hubitat Room Lighting parity matrix

This document is the release gate for any claim that this integration perfectly
mimics Hubitat Room Lighting. It deliberately separates **inventory**,
**implementation**, and **behavioral proof**:

- A feature is *catalogued* when `tests/golden_master/feature_inventory.json` names
  its authoritative public or pinned source and maps it to at least one structurally
  valid scenario record. A self-declared case ID alone is not feature coverage.
- A feature is *locally implemented* only to the extent described in its status row
  and protected by focused local contracts.
- A feature is *proven* only after the same valid scenario is run on Hubitat and Home
  Assistant with retained, comparable event, timer, command, state, and version
  traces.

Passing local tests cannot change a case to `Proven`. A matching final lamp state is
also insufficient: command parameters, ordering, logical state, indicator state,
pending work, and failure behavior must agree.

## Current gate snapshot

| Gate | Current result |
| --- | --- |
| Source-aware feature inventory | Every currently identified feature record has authoritative source metadata and one or more mapped case IDs; the machine-derived total is informational, not proof that no source feature was missed |
| Catalog structure | Feature/source mappings, case IDs, and proof-obligation records are structurally validated by `tests/test_golden_master_catalog.py`; this does not execute their behavior |
| Proof obligations | Every case has 3-8 explicit `PASS iff` obligations. Fixed invariants require per-system literal assertions plus a direct cross-system assertion; cataloguing proves none of them |
| Local automated suite | Local model/controller/flow/importer/entity/harness contracts run against the pinned development environment; an exact count is intentionally not used as a parity metric |
| Paired live evidence | **No case is Proven**; every `live_evidence` record remains `unproven` |
| Production Home Assistant changes | **None**; household deployment and live-device testing are intentionally deferred until the homeowner is present |
| Complete-parity claim | **Blocked** until the authoritative-source inventory is complete and every mapped obligation is Proven on the declared support matrix |

`tests/golden_master/feature_inventory.json` is the source-aware feature denominator;
`tests/golden_master/cases.json` contains its paired scenarios and `PASS iff` proof
obligations. Neither is a source of proven Hubitat behavior. The private manifest
generated for a future run is catalog-hash bound and starts with every mapping
disabled; it cannot accidentally claim evidence for an unexecuted case.

## Status vocabulary

- **Implemented/local**: the corresponding code path and local contract tests exist.
- **Partial/local**: useful implementation and focused local tests exist, but one or
  more locally testable branches, GUI surfaces, recovery paths, or case-matrix
  variants are still missing. A partial row is not complete feature coverage.
- **Implemented/live-dependent**: code and local tests exist, but a real integration,
  device, driver, scheduler, or undocumented Hubitat rule determines exact parity.
- **Partial/live-dependent**: a known local implementation or matrix gap remains, and
  real integration/device behavior is also required to settle equivalence.
- **Partial/transport**: the safe Home Assistant behavior is implemented, but the
  underlying transport cannot be equated to Hubitat without lower-layer evidence.
- **Unproven**: no accepted paired Hubitat/Home Assistant evidence bundle exists.

The implementation status below is a static engineering assessment. The evidence
column is the parity verdict and remains authoritative.

## P0: core state machine

| ID | Feature | Implementation status | Paired evidence |
| --- | --- | --- | --- |
| GM-P0-01 | Basic motion activation reaches configured targets | Implemented/local | Unproven |
| GM-P0-02 | Logical active, physical device, and indicator remain independent | Implemented/local | Unproven |
| GM-P0-03 | Act and Off participation are independent | Implemented/local | Unproven |
| GM-P0-04 | Activation may intentionally target a device off | Implemented/local | Unproven |
| GM-P0-05 | Multiple activation means are OR alternatives | Implemented/local | Unproven |
| GM-P0-06 | Conditions block operations and never become triggers | Implemented/local; first-class OR blockers plus optional advanced HA conditions | Unproven |
| GM-P0-07 | Any true blocker prevents the operation | Implemented/local | Unproven |
| GM-P0-08 | Logical optimization and partial reactivation | Implemented/local | Unproven |
| GM-P0-09 | Elapsed Turn Off from first or most-recent accepted activation | Partial/local; acceptance ordering and distinct first/last deadline policies are tested, but wall-clock execution, collision boundaries, and Hubitat timing are not | Unproven |
| GM-P0-10 | Per-device Force bypasses state optimization | Implemented/local | Unproven |
| GM-P0-11 | Single-motion inactive stay timer | Partial/local; zero-duration execution, scheduling, and reactivation cancellation are tested, but the complete real-time boundary/event trace is not | Unproven |
| GM-P0-12 | All-motion aggregation | Implemented/local | Unproven |
| GM-P0-13 | Any-motion-inactive path | Implemented/local | Unproven |
| GM-P0-14 | Stays Pending blocks unrelated Turn Off means | Implemented/local | Unproven |
| GM-P0-15 | Active motion blocks unrelated Turn Off means | Implemented/local | Unproven |
| GM-P0-16 | Vacancy cleanup turns manually operated participants off even when already partially off | Partial/local; the configuration/runtime path exists, but the manually-on, logically-inactive vacancy trace lacks a focused local contract | Unproven |
| GM-P0-17 | Independent Activation and Turn Off disable/re-enable latches | Implemented/local; GUI rejects disable-only latch pairs | Unproven |
| GM-P0-18 | A blocked Turn Off is not replayed automatically | Implemented/local | Unproven |
| GM-P0-19 | Activation delay does not require the source to remain active | Implemented/local | Unproven |
| GM-P0-20 | Fresh activity cancels only applicable pending Turn Off work | Partial/local; individual cancellation paths exist, but the accepted/rejected off-delay, grace, elapsed, stay, and transition matrix is incomplete | Unproven |
| GM-P0-21 | All-off indicator reconciliation | Implemented/local | Unproven |
| GM-P0-22 | Manual-off lockout and reset policies | Implemented/live-dependent; physical/digital provenance varies by HA integration | Unproven |
| GM-P0-23 | Manual-level override, physical-only filtering, and all-off reset | Implemented/live-dependent; optional physical-only provenance is best effort | Unproven |
| GM-P0-24 | Profile adjustment never activates an inactive room | Implemented/local | Unproven |
| GM-P0-25 | App Pause blocks both Activation and Turn Off | Partial/local; immediate and delayed gates are implemented, but the all-pending-work matrix and Hubitat cancel/freeze/consume policy require isolated live comparison | Unproven |
| GM-P0-26 | Controller commands do not recursively retrigger the room | Implemented/live-dependent; an HA-wide tracker has local contracts for delayed entity-scoped contexts, bounded contextless target/native-fade matching, cross-room recognition, supersession, failure, and unload cleanup. Real provenance remains integration-dependent and contextless identical manual reports are not always causally distinguishable | Unproven |
| GM-P0-27 | Multiple rooms remain isolated, including shared devices | Implemented/live-dependent; isolated room controllers now share one root manager, application-wide provenance tracker, serialized command coordinator, latest-room ownership record, and conflict/failure diagnostics. There is deliberately no hidden room priority. Exact real-device interleavings and Hubitat behavior still require paired evidence | Unproven |

## P1: extended Room Lighting behavior

| ID | Feature | Implementation status | Paired evidence |
| --- | --- | --- | --- |
| GM-P1-28 | All selected contacts stay closed before Turn Off | Implemented/local | Unproven |
| GM-P1-29 | Wait-for-both preserves independently elapsed motion/contact stays | Implemented/local | Unproven |
| GM-P1-30 | Repeated illuminance reports and on/off hysteresis | Implemented/live-dependent; identical-state delivery depends on the sensor integration | Unproven |
| GM-P1-31 | Presence arrival, everyone absent, and presence blockers | Implemented/local with unknown/unavailable fail-safe behavior | Unproven |
| GM-P1-32 | Switch-origin filtering and activating-switch-only behavior | Implemented/live-dependent; origin metadata varies by integration | Unproven |
| GM-P1-33 | Fixed/sun time, offsets, weekday, mode, midnight, DST, and Day Groups | Implemented/local | Unproven |
| GM-P1-34 | Per-profile stay duration and in-flight retiming | Implemented/local; arbitrary Home Mode rows expose independent motion/contact stay enablement and duration in the dedicated mode workspace | Unproven |
| GM-P1-35 | Full pre-activation restore | Implemented/local | Unproven |
| GM-P1-36 | Global and per-profile preset-off capture/settings | Implemented/local; existing ordinary profiles can capture only their preset Turn Off table without replacing unrelated profile fields | Unproven |
| GM-P1-37 | Preset transition, grace, hard-off, and cancellation | Partial/local; core cadence, grace scheduling, hard-off, and cancellation paths are tested, but every transition/grace/final-hard-off intervention boundary is not | Unproven |
| GM-P1-38 | Native device fade time | Implemented/live-dependent; local contracts distinguish native Activation/conventional-Off fade from preset software cadence and omit fade for switch-coerced members. Real driver commands, reports, and timing require device evidence | Unproven |
| GM-P1-39 | Software transition timing, cancellation, stop, restart, and unload safety | Partial/live-dependent; absolute cadence, latency compensation, restart continuation, force separation, unload gates, and terminal-only discrete/static endpoint commands have focused contracts. Exact every-tick interventions and real scheduler/driver timing remain unproven | Unproven |
| GM-P1-40 | RGB/RGBW, CT, dimmer, switch, shade, blind tilt, and stateless button matrix | Partial/live-dependent; service routing and coercion have focused tests, while conditional capability support, missing metadata, cover-open support, and real reports remain provisional/live-dependent | Unproven |
| GM-P1-41 | Initial capture, optional Capture Device command surface, and explicit recapture without unrelated-row corruption | Partial/local; initial/named replacement and narrow existing-profile Activation/preset-Off capture have focused tests, but the complete helper/add/edit/recapture/remove/re-add/per-profile row-diff sequence is not covered end to end | Unproven |
| GM-P1-42 | Optional Activator child creation/naming, command families, types, overrides, and Act/Off participation | Partial/local; activator facets and core overrides exist, but the complete child-lifecycle/type/command/participation matrix and real capability surfaces are not established | Unproven |
| GM-P1-43 | Activator condition bypass is narrowly scoped | Partial/local; narrow bypass logic exists, but the single and combined pause/latch/manual-off/do-not/optimization gate matrix is absent | Unproven |
| GM-P1-44 | Last-command, all-on, any-on, all-set, and indicator-only modes | Partial/local; core truth-table and indicator-only command exclusion are tested, while asynchronous real-device reports and tolerance boundaries remain live-dependent | Unproven |
| GM-P1-45 | Restart restores pending deadlines, stays, grace, and transitions | Partial/local; serialization, overdue elapsed consumption, absolute transition continuation, stale-config/profile rejection, and all-off guards are tested, but the full 25/50/90-percent operation matrix and real HA restart ordering remain live-dependent | Unproven |
| GM-P1-46 | Unknown/unavailable entities fail safe and recover predictably | Partial/local; focused fail-safe edges exist, but command skipping, retries, diagnostics, recovery resync, and driver behavior are not covered as one matrix | Unproven |
| GM-P1-54 | Mode changes used explicitly as Activation and Turn Off means | Implemented/local; profile selection and operation dispatch exist, while exact pinned ordering and unchanged-value behavior require paired evidence | Unproven |
| GM-P1-55 | Restart restores logical/profile/latch/snapshot/preexisting state surfaces | Partial/local; individual serialization paths exist, while every isolated and combined reset/restore policy requires paired restart evidence | Unproven |
| GM-P1-56 | Per-profile Act, Off, and Force settings remain independent | Implemented/local; the dedicated multi-room mode workspace round-trips independent Act/Off/Force/Type/target rows for every device and arbitrary mode, while the complete profile-switch/edit/command matrix is unproven | Unproven |
| GM-P1-57 | Variable level and color-temperature targets and fallbacks | Implemented/local; dynamic target resolution exists, while sampling boundaries and invalid-value policies require paired proof | Unproven |
| GM-P1-58 | Variable elapsed Turn Off duration and fallbacks | Implemented/local; entity-provided duration resolution exists, while unit, sampling, retiming, and invalid-value behavior require paired proof | Unproven |

## P2: long-tail, concurrency, and transport

| ID | Feature | Implementation status | Paired evidence |
| --- | --- | --- | --- |
| GM-P2-47 | Lock, acceleration, variables, arbitrary attributes, and button gestures | Partial/live-dependent; guided means, stateful toggle controls, and native HA trigger-editor toggle gestures have local schema/routing paths, but the full dropdown/operator/gesture matrix and integration-specific payloads remain live-dependent | Unproven |
| GM-P2-48 | Create Transition from captured source table `T` to the runtime-selected normal Activation target table | Implemented/live-dependent; a dedicated reserved `T` capture feeds the current default/mode/time-period destination and its participation/Force/Type settings, with no endpoint or reverse selector. Exact cadence, repeated-Activate, stop-boundary, and driver behavior require paired evidence | Unproven |
| GM-P2-49 | Simultaneous Activation/Turn Off ordering | Implemented/live-dependent; scheduler race ordering must be compared repeatedly | Unproven |
| GM-P2-50 | Profile changes during pending operations | Partial/local; individual policy paths exist, but start/midpoint/final-tick coverage across delay, stay, grace, and transition is absent and Hubitat boundaries are unknown | Unproven |
| GM-P2-51 | Repeated delayed-activation coalescing/reset behavior | Partial/local; latest-event replacement, blocked-second retention, due-time profile resolution, and a dequeued-callback lock race are tested, but the full burst/spaced/alternating matrix and Hubitat queue/coalesce policy are unknown | Unproven |
| GM-P2-52 | All Set comparisons and capability tolerances | Implemented/live-dependent; Hubitat driver rounding is undocumented | Unproven |
| GM-P2-53 | Zigbee Group Messaging behavior | Partial/transport: activator-only, hybrid group/member selection and fail-closed fallback are implemented, but an HA group service call does not prove Zigbee multicast, group IDs, retries, acknowledgements, or failed-member behavior | Unproven |
| GM-P2-54 | Zigbee retry, acknowledgement, and failed-member matrix | Partial/transport: packet-level retry and delivery evidence is required separately from group-addressing and command-selection proof | Unproven |

## Current-version and GUI surface

| ID | Feature | Implementation status | Paired evidence |
| --- | --- | --- | --- |
| GM-LIVE-01 | Room/area bootstrap suggestions and capture | Partial/local; deterministic registry bootstrap/additive merge is tested, but the current eligible-device suggestion and initial-capture surface requires live registry/UI proof. HA area bootstrap does not infer a Hubitat mode entity, Mode Lighting tables, or exact mode/profile mappings | Unproven |
| GM-LIVE-02 | Device Control table and Type coercion | Partial/live-dependent; the sidebar has capability-aware Type controls and conditionally reveals compatible target fields, while incomplete metadata and real command support remain device/integration dependent | Unproven |
| GM-LIVE-03 | Manual device probe and no-report marker | Implemented/live-dependent; reversible probe/result storage is locally tested, while report timing and the no-report boundary require real integrations | Unproven |
| GM-LIVE-04 | Update rebuilds subscriptions/schedules and discovers additions | Partial/local; the runtime Update button rebuilds current listeners/jobs, while the same sidebar provides inert area-suggestion preview and atomic scope save/reload. Exact Hubitat single-page Update/selector-refresh behavior remains unproven | Unproven |
| GM-LIVE-05 | Stateless button output on Activation and Turn Off | Partial/local; repeated HA `button.press` routing is tested for Act and Off, but Hubitat command/action/button-number semantics have no established HA equivalent and require paired evidence | Unproven |
| GM-LIVE-06 | v1.2.3 Activate-as-Group activator ON behavior | Partial/local; guarded HA group selection exists, while exact activator-ON eligibility, capability reporting, and target-device behavior remain live-dependent | Unproven |
| GM-LIVE-07 | Scene activator ON versus direct level/color overrides | Partial/local; plain-on and override routing exist, but the complete scene/type/member trace matrix and real driver surfaces are absent | Unproven |
| GM-LIVE-08 | Indicator-only members influence state but receive no commands | Partial/local; core indicator modes and command exclusion are locally tested, while asynchronous report ordering and driver boundaries require live evidence | Unproven |
| GM-LIVE-09 | Native fade and app-driven transition remain distinct | Partial/live-dependent; local contracts distinguish native single-command fade from app-driven cadence and terminal-only discrete endpoints, while exact real-driver command shapes, reports, and timing remain unproven | Unproven |
| GM-LIVE-10 | Preset-transition stop switch | Partial/local; transition-kind scoping is tested, but polarity, boundary, retained value, reset/restart, and post-completion behavior are not | Unproven |
| GM-LIVE-11 | Multi-device commands have no invented legacy metering delay | Implemented/live-dependent; no application sleep is introduced, while ordering, inter-command latency, reliability, and packet behavior require live traces | Unproven |
| GM-LIVE-12 | Exhaustive current v1.2.3 menus, conditional fields, and historical ZGM opt-in migration | Partial/live-dependent; one complete sidebar now covers all modeled sections with progressive disclosure and authoritative Python validation. The lock-menu discrepancy, pre-2.3.3 ZGM migration, exact defaults/reveal rules, and pinned Hubitat UI comparison remain unresolved | Unproven |
| GM-LIVE-13 | Legacy Room/Motion/Mode/Group/Scene/Transition import | Partial/local; conservative typed mapping, redaction, mandatory review, initially-paused safety, and a bounded persisted warning/unmapped-field audit are implemented. The observed Motion Lighting 1.6.5 `deviceList` schema now has explicit per-mode device/delay/lux/manual-behavior mapping tests; unobserved private fields and full pre/post-import behavioral equivalence remain unresolved | Unproven |
| GM-LIVE-14 | Multi-device blocker and no-one-home semantics | Implemented/local | Unproven |
| GM-LIVE-15 | Public-versus-pinned contact and lock direction claims | Partial/live-dependent; public feature-page directions conflict with the pinned menu census and every direction requires an explicit disposition and paired behavior result | Unproven |

## Home Assistant-only extensions

Fan-percentage targets and compatible light-effect forwarding are optional HA features,
not capabilities found in the pinned Hubitat Room Lighting census. They are excluded
from the original-feature inventory and need separate live HA device validation; their
presence cannot improve or reduce a Hubitat parity verdict.

## Known equivalence boundaries

- The HA UI intentionally mirrors Hubitat's information architecture, not its exact
  HTML or pixel-for-pixel layout. A minimal config flow creates one workspace; the
  admin-only sidebar owns room scope, the arbitrary-mode device matrix, and all
  normal and advanced behavior. New, missing, deliberately unmapped, and unavailable
  mode values fail closed. Exact Hubitat reveal/default/validation behavior remains
  a paired UI gate.
- Hubitat's public feature page advertises contact-open/contact-closed and
  lock-locked/lock-unlocked directions more broadly than the pinned child menus
  observed in the census. Each source claim, pinned-version disposition, and HA path
  must remain explicit; a missing pinned or HA path is not silently waived.
- Hubitat's Update lifecycle is still not assumed identical: the runtime Update
  entity rebuilds the current room's subscriptions and schedules, while sidebar area
  preview plus atomic save additively changes scope and reloads the root application.
  This is not evidence of Hubitat's exact save/update/selector-refresh behavior.
- Area bootstrap suggests eligible entities from the selected HA area. It does not
  guess a mode entity. The sidebar workspace discovers the selected entity's current
  options and preserves configured orphan values; incomplete imported mode mappings
  remain disabled for review.
- Home Assistant capability metadata and native selectors do not guarantee that a
  real entity supports every exposed command. Permissive missing metadata and cover
  command support require explicit live validation.
- Hubitat private export schemas vary. The observed legacy Motion Lighting 1.6.5
  schema used by the inspected rooms is decoded from `deviceList` and has local
  per-mode mapping contracts. The importer only enables fields it can map
  unambiguously; unknown data is redacted, surfaced for mandatory review, and kept
  inert. Successful parsing is not behavioral import parity, and opaque fields must
  remain visible rather than guessed.
- Physical-versus-digital event provenance and identical-state sensor reports are not
  uniform across Home Assistant integrations.
- HA `button.press` can repeat a stateless output action, but it does not by itself
  establish Hubitat's command name, action, or button-number semantics.
- The pinned manual-off surface has a real manual-on reset and an optional
  mode/profile reset. Neither the census nor the current HA implementation claims a
  manual-off timeout.
- Zigbee transport parity requires packet-level proof. Entity-service traces alone
  can prove command selection, not radio behavior.
- Several Hubitat collision, delayed-event, restart, rounding, transition, and
  Pause policies are undocumented. Local plumbing does not establish whether
  pending work is canceled, frozen, resumed, consumed, or retimed identically;
  those cases remain unproven until tested on the pinned Hubitat version.
- No production Home Assistant installation or household device integration has run
  this release. Local fixtures and isolated-container UI/startup checks establish
  engineering contracts, not real-device or paired Hubitat behavior.

## Golden-master protocol

For every case:

1. Pin Hubitat platform and Room Lighting versions, Home Assistant version,
   integration revision, device firmware, driver/integration versions, and timezone.
2. Configure equivalent isolated rooms and export both normalized configurations.
3. Establish identical physical, logical, activator, indicator, latch, profile, and
   pending-timer state.
4. Apply synchronized stimuli while recording monotonic timestamps.
5. Retain raw and normalized events, scheduled/cancelled jobs, downstream commands
   and parameters, state transitions, diagnostics, and final state.
6. Evaluate every case-specific `PASS iff` assertion; do not substitute a visual
   observation or final-state-only comparison.
7. Repeat races, timer boundaries, DST cases, and device-driver cases enough to show
   deterministic behavior.
8. Accept a result as `Proven` only after the evidence bundle is complete, redacted,
   version-scoped, and reviewed.

## Sources of truth

- [Hubitat Room Lighting documentation](https://docs2.hubitat.com/en/apps/room-lighting)
- [Hubitat Room Lighting feature page](https://hubitat.com/home-automation/room-lighting)
- [Hubitat staff: importing legacy lighting apps](https://community.hubitat.com/t/importing-lighting-apps-into-room-lighting/93365)
- [Hubitat staff: Zigbee Group Messaging scope](https://community.hubitat.com/t/zigbee-group-messaging-in-room-lights/99766)
- [Hubitat staff: activator ON versus Activate](https://community.hubitat.com/t/activator-device-on-does-not-do-the-same-thing-as-activate-button-in-rl-app/105397)
- [Hubitat staff: in-app Activate ignores restrictions/current state](https://community.hubitat.com/t/room-lighting-not-turning-on-all-lights/108976)
