# Hubitat Room Lighting feature census

This is a working census of the feature surface that the parity gate must cover. It combines the
public Room Lighting documentation with an isolated inspection of Hubitat platform `2.5.0.159`,
Room Lighting child app `1.2.3` dated `2025-06-26`. It is a coverage inventory, not proof that the
Home Assistant behavior matches Hubitat. Menu presence and saved field names also do not prove
undocumented runtime semantics.

`tests/golden_master/feature_inventory.json` records the authoritative public or pinned source for
each identified feature and maps it to one or more cases in `tests/golden_master/cases.json`.
Structural tests validate that source-to-feature-to-case graph and the proof-obligation shape; they
do not run either system or prove that a behavior is implemented. Every case remains `unproven`
until paired traces from both systems satisfy every applicable obligation. Current case, feature,
and criterion totals are computed from those JSON files and are not themselves a completeness claim.

## Inspected legacy Motion Lighting rooms

On 2026-07-21, six existing Motion Lighting 1.6.5 children were inspected on the
non-production Hubitat and left paused. Together they exercise the migration shape
the user needs: four named Hub modes (`Away`, `Day`, `Evening`, and `Night`), a
variable subset of active modes per room, independent switch/dimmer/color-temperature
participation, per-mode levels and Kelvin values, per-mode inactivity delays,
off-only vacancy modes, additional off-only devices, lux-on and lux-off thresholds,
additional motion off blockers, mode-change adjustment, manual-off lockout, and
physical/digital level override choices.

The Home Assistant importer decodes the observed fields from Export/Import/Clone's
`deviceList` representation and creates independent profiles for every represented
mode. A Home Mode value not represented by the source is deliberately left unmapped
and inert. The source apps remain the behavioral oracle; this census and a successful
import are not paired runtime proof.

## Room and device setup

- Any number of Room Lights child automations; one room or arbitrary device set per child.
- One or more Rooms can bootstrap the name, controlled devices, motion/contact/lux/button means,
  and captured current values.
- Controlled capabilities: RGB/RGBW, color temperature, dimmer, switch, shade, blind, and stateless
  button controller.
- Per-device Type coercion plus independent Act, Off, and Force participation.
- Per-device setup probe, current-state marker, initial capture, and explicit re-capture.
- Activation targets can be on, off, level, color temperature, color, cover position/tilt, button
  press, or ignored as appropriate to the selected pinned Hubitat type.
- Fixed or variable level and color-temperature target values.

Coverage: `GM-P0-01` through `GM-P0-04`, `GM-P0-10`, `GM-P1-35`, `GM-P1-36`,
`GM-P1-38` through `GM-P1-41`, `GM-P1-56`, `GM-P1-57`, and `GM-LIVE-01` through
`GM-LIVE-05`.

## Profiles, lighting periods, and capture

- One default device table or separate tables selected by Hub Mode or Time Period.
- Per-profile Act, Off, Force, target values, preset-off values, and stay durations.
- Fixed-time, sunrise, and sunset period starts with offsets.
- Named Day Groups reusable by multiple periods.
- Profile adjustment on mode/period change applies only while the room is active.
- Explicit re-capture operations and an optional Capture Device child command surface. The current
  HA flow can create the equivalent optional capture helper and update only the Activation or preset
  Turn Off table of an existing ordinary profile from available stateful devices while preserving
  its other fields and uncaptured values.

Stable live configuration names include `schedTypeL`, `dayGroups`, `dayGroupNdx`, `stay.{profile}`,
`time{period}.{dayGroup}`, `atTime{period}.{dayGroup}`, and
`atSunriseOffset{period}.{dayGroup}`.

Coverage: `GM-P0-24`, `GM-P1-33`, `GM-P1-34`, `GM-P1-41`, `GM-P1-56`,
`GM-P1-57`, `GM-P2-50`, and `GM-LIVE-09` through `GM-LIVE-12`.

## Means to Activate

The live `onMeans` menu exposes:

- motion becomes active;
- contact opens;
- illuminance falls;
- switch turns on or turns off, optionally physical-only;
- button is pressed or toggle with button press;
- fixed/sun time and a separate days-of-week schedule;
- someone arrives;
- acceleration becomes active;
- lock unlocks;
- mode becomes;
- Create Transition;
- custom attribute; and
- Don't Activate (vacancy behavior).

Multiple means are OR alternatives. Illuminance evaluates every matching report, not only threshold
crossings. Delay Activation delays the accepted event; it does not require the source to remain in
its triggering state. The Activate Options surface can restrict switch-triggered Activation to the
accepted originating switch rather than commanding the other configured switches.

The current HA mapping exposes both stateful toggle controls and native trigger-editor gestures.
Either follows the room's logical toggle path. Schema, subscription, and routing contracts are local;
exact device-event payload and Hubitat gesture semantics remain live-dependent.

Coverage: `GM-P0-05`, `GM-P0-08`, `GM-P0-09`, `GM-P0-16`, `GM-P0-19`,
`GM-P0-20`, `GM-P1-30` through `GM-P1-33`, `GM-P1-54`, `GM-P2-47`,
`GM-P2-49` through `GM-P2-51`, `GM-LIVE-12`, and `GM-LIVE-15`.

## Means to Turn Off

The live `offMeans` menu exposes:

- any motion becomes inactive;
- all selected motion stays inactive;
- any contact closes;
- all selected contacts stay closed;
- illuminance rises;
- switch turns on or turns off, optionally physical-only;
- button is pressed;
- fixed/sun time and a separate days-of-week schedule;
- fixed elapsed time or variable elapsed time;
- everyone has left;
- mode becomes;
- custom attribute; and
- Don't Turn Off.

Motion and contact stays can run independently or wait for both. When waiting for both, each
condition has its own elapsed interval and the longer applicable deadline controls completion.
The vacancy-cleanup option can Turn Off participating devices that are still on even when the room
was never logically Activated and is already partially off.

Coverage: `GM-P0-11` through `GM-P0-14`, `GM-P0-18`, `GM-P0-20`, `GM-P1-28`
through `GM-P1-34`, `GM-P1-54`, `GM-P1-58`, `GM-P2-47`, `GM-LIVE-12`, and
`GM-LIVE-15`.

## Conditions, latches, and manual behavior

- Activation and Turn Off conditions are OR blockers and never become triggers themselves.
- Multi-device switch/contact/lux/presence blockers block when any selected device satisfies the
  chosen condition; No One Home blocks only when none of the selected presence devices is present.
- Independent Disable/Re-Enable event latches exist for Activation and Turn Off.
- App Pause is separate from those two latches.
- Don't Activate after manual Turn Off latches after an external off and clears on a real manual-on
  event; an optional mode/profile reset is available.
- No manual-off timeout is present in the pinned census or claimed by the current HA implementation.
- Prevent motion-inactive Turn Off after a level change can optionally consider physical level
  events only. The latch compares against the Activation level and clears on the configured all-off
  condition.
- Stays Pending and currently-active motion can block unrelated Turn Off paths.
- Preserve devices already on before Activation and reconcile logical state through explicit
  all-off indicator switches.

Coverage: `GM-P0-06`, `GM-P0-07`, `GM-P0-14`, `GM-P0-15`, `GM-P0-17`,
`GM-P0-18`, `GM-P0-21` through `GM-P0-26`, `GM-P1-31`, and `GM-LIVE-14`.

## Turn Off methods and transitions

- Conventional hard off.
- Restore the complete pre-Activation state.
- Global or per-profile preset-off targets.
- Native device fade time.
- App-driven Activation and preset-off transitions with duration and command interval.
- Preset-off grace: reach the preset, hold it for the grace duration, then hard off.
- Optional switch to stop a preset-off transition.
- Create Transition uses captured source table `T` and the normal Activation target table, with
  duration, interval, and stop switch. It is source-to-target; no reverse selector is exposed.
- The current HA editor has a dedicated confirmed capture for reserved source table `T`; it does not
  expose arbitrary endpoint profiles. The destination is resolved at execution from the active
  default, mode, or time-period Activation profile, including that destination's participation,
  Force, and Type settings.
- Focused HA contracts distinguish native device fade for normal Activation/conventional Turn Off
  from app-driven cadence and defer discrete switch/button/static fields to one terminal command in
  software transitions. Exact driver reports, timing, and Hubitat endpoint boundaries remain
  dependent on live validation.

Coverage: `GM-P1-35` through `GM-P1-39`, `GM-P2-48` through `GM-P2-51`, and
`GM-LIVE-09` through `GM-LIVE-10`.

## Activator and indicator

- Optional, nameable Room Lights Activator child with Switch, Dimmer, Bulb, Full, and Shade types
  for voice, group, scene, shade, and button command surfaces. Home Assistant projects a
  multi-capability Activator into coordinated domain-specific entities on one child
  device.
- Plain activator `on` normally applies the captured table; the group-on option instead sends plain
  ON semantics.
- Activator level, color, color-temperature, position, and related commands override table values,
  while Act/Off participation remains authoritative.
- Activator condition-bypass choices are scoped; they do not silently bypass every latch.
- Indicator modes: last activator command, all indicator members on, any member on, or all targets
  set. Indicator-only members have both Act and Off disabled.

Coverage: `GM-P0-02`, `GM-P1-42` through `GM-P1-44`, `GM-P2-52`, and
`GM-LIVE-06` through `GM-LIVE-08`.

## Home Assistant-only extensions

The current integration can control fan percentage and can forward a light effect reported by a
compatible Act-enabled Home Assistant light. Neither surface was found in the pinned Hubitat Room
Lighting census. They are optional HA extensions, are outside the original-feature parity
inventory, and require their own live HA device validation.

## Zigbee Group Messaging

Zigbee Group Messaging applies only to eligible commands issued through the Activator. Ordinary
motion, time, sensor, and direct Room Lighting operations continue to use member commands. A mixed
group may use one Zigbee group command for its Zigbee members and individual commands for other
members.

A Home Assistant group-entity service call is not by itself proof of Zigbee radio multicast. The
parity gate therefore requires packet-level destination/group IDs, command counts, retries,
acknowledgement behavior, latency, and failed-member outcomes.

The Hubitat 2.3.3 opt-out-to-opt-in migration is also an explicit obligation: opening a Room Lights
child created before that change deselects legacy ZGM, and intentional use must be affirmatively
re-enabled and saved. That historical state transition is catalogued separately from current packet
behavior and remains live-unproven.

Coverage: `GM-P2-53`, `GM-P2-54`.

## Lifecycle, concurrency, and import

- Hubitat Update and newly-selectable-device behavior are census targets. In the current HA
  implementation, the runtime Update button rebuilds listeners/jobs for saved configuration;
  additive area discovery is a separate options save/reload action. Their exact UI lifecycle is
  unproven.
- HA serializes selected runtime flags, snapshots, deadlines, stay-start timestamps, and eligible
  software-transition state. Focused local tests cover selected reconstruction, expiration, stale
  configuration rejection, and fail-closed paths. They do not establish the full 25/50/90-percent
  operation matrix, real HA restart ordering, or Hubitat-equivalent remaining-time semantics.
- Unknown/unavailable fail-safe edges have focused local tests, but complete command skipping,
  retry, diagnostics, and recovery behavior remains unproven with real devices.
- A shared HA-wide command-origin tracker has local contracts for long-lived entity-scoped contexts,
  bounded contextless target matching, native-fade intermediate reports, shared-room recognition,
  supersession, failed calls, and unload cleanup. Contextless causality and integration provenance
  remain inherently live-dependent.
- One HA root config entry owns a manager of room-subentry controllers. Room state remains isolated,
  while shared commands use application-wide provenance, deterministic serialization, latest-room
  ownership records, and conflict/failure diagnostics without an invented priority policy. Exact
  final-state arbitration still requires paired-live interleavings.
- Simultaneous Activation/Turn Off and repeated delayed events have scenario records and selected
  local contracts; exact collision ordering, scheduler boundaries, and Hubitat coalescing policy
  remain unproven.
- The importer recognizes Room Lighting, Motion Lighting, Mode Lighting, Group-2.1, Scene-1.2, and
  Scene Transition inputs and initially pauses accepted mappings. The inspected Motion Lighting
  1.6.5 `deviceList` shape has an explicit decoder and per-mode contracts. Other opaque private
  schemas, incomplete mode mappings, and full pre/import/post-import behavioral equivalence remain
  unresolved; ambiguous features are disabled for review rather than guessed.
- The persisted import review audit is JSON-safe, redacted, and bounded. It retains warning context
  plus unmapped group/field names and counts, but not raw unmapped values, replacement rows, source
  payloads, or credentials. This auditability does not make an opaque private schema equivalent.

Coverage: `GM-P0-26`, `GM-P0-27`, `GM-P1-45`, `GM-P1-46`, `GM-P1-55`,
`GM-P2-49` through `GM-P2-51`, and `GM-LIVE-11` through `GM-LIVE-13`.

## Evidence limitations

- Public documentation does not define every event-ordering, timer-collision, device-driver,
  tolerance, or transport detail.
- Private Hubitat export schemas vary by app version. Unknown fields must be retained as warnings and
  disabled rather than guessed.
- HA area bootstrap does not guess a mode entity. The selected Home Mode entity's options and
  imported mappings are managed explicitly in the dedicated sidebar workspace.
- The current HA UI uses one complete admin sidebar with progressive sections for scope, arbitrary
  modes, means, blockers, overrides, profiles/periods/capture, transitions, activator/indicator, and
  diagnostics. The config flow only creates the singleton workspace. Exact Hubitat reveal rules,
  defaults, validation, and one-page Update behavior still require pinned GUI comparison.
- Repeated HA `button.press` calls establish only local routing. Hubitat command/action/button-number
  semantics for stateless controllers remain unknown.
- Home Assistant integrations vary in physical/digital context propagation and identical-state report
  behavior.
- A logical HA group service call is not evidence of Zigbee multicast, group IDs, retries,
  acknowledgements, or failed-member behavior; packet-level evidence is required.
- Exact delay, stay, grace, transition, pause, collision, and restart behavior requires controlled
  clock and real-restart matrices on both systems.
- No production Home Assistant installation or household device has exercised this release. Local
  HA fixtures and isolated-container startup/UI checks are not real-device or paired behavioral
  evidence.
- Hubitat's public feature page advertises contact-open/contact-closed and
  lock-locked/lock-unlocked events for both Activation and Turn Off, while the pinned child menu
  exposed only contact-open and lock-unlock Activation, contact-close Turn Off, and no Turn Off
  lock option. `GM-LIVE-12` and `GM-LIVE-15` must retain and resolve every source/version direction
  discrepancy without inventing a field or silently narrowing the public claim.
- Neither passing unit tests nor a structurally complete scenario inventory is behavioral proof.
  Complete parity additionally requires a source-complete feature inventory and retained paired
  runs satisfying every mapped obligation for every declared support-matrix variant. A closed set
  of self-declared case IDs is not sufficient.

## Sources

- [Hubitat Room Lighting documentation](https://docs2.hubitat.com/en/apps/room-lighting)
- [Hubitat Room Lighting feature page](https://hubitat.com/home-automation/room-lighting)
- [Hubitat staff: importing legacy lighting apps](https://community.hubitat.com/t/importing-lighting-apps-into-room-lighting/93365)
- [Hubitat staff: Zigbee Group Messaging scope](https://community.hubitat.com/t/zigbee-group-messaging-in-room-lights/99766)
- [Hubitat staff: activator ON versus Activate](https://community.hubitat.com/t/activator-device-on-does-not-do-the-same-thing-as-activate-button-in-rl-app/105397)
- [Hubitat staff: in-app Activate ignores restrictions/current state](https://community.hubitat.com/t/room-lighting-not-turning-on-all-lights/108976)
