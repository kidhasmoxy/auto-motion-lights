# Room Lighting for Home Assistant

Room Lighting is a UI-configured Home Assistant custom integration inspired by
Hubitat's Room Lighting app. Each Home Assistant config entry represents one room,
so the same installation can manage any number of independently configured rooms.

> [!IMPORTANT]
> This project does **not** currently claim perfect or 100% Hubitat parity. The
> source-aware inventory maps every currently identified Hubitat feature to one
> or more paired cases and explicit `PASS iff` proof obligations, but **no case**
> has accepted paired Hubitat/Home Assistant evidence. Catalog and feature counts
> are computed from the checked-in JSON rather than treated as a completeness
> claim. See the
> [parity matrix](docs/PARITY_MATRIX.md) for the current evidence and known gaps.

## What it creates

Each configured room creates one virtual Room Lighting device with these entities:

- An optional **Room Lights Activator** with Hubitat-style `switch`, `dimmer`,
  `bulb`, `full`, or `shade` capability types. Home Assistant exposes a full
  Activator as coordinated light, cover, switch, and ordinary push-button entities
  on one child device; direct level, color, color-temperature, position, and tilt
  commands are forwarded only to compatible Act-enabled members.
- A **Room Lighting enabled** switch intended to model Hubitat app Pause across
  Activation and Turn Off. Immediate local gates are tested; Hubitat's exact policy
  for every kind of pending work remains a paired-live requirement.
- **Test Activate**, **Test Turn Off**, **Update**, **Capture**, and
  **Stop Transition** buttons.
- A diagnostic **Status** sensor with the room's logical state, selected profile,
  pending timers, and last decision reason.

The integration also registers actions for activate, turn off, toggle, test,
pause/resume, re-evaluate, capture, and stopping a transition. The `config_entry_id`
selector in each action chooses the room, which avoids relying on generated entity
IDs.

Fan-percentage targets and compatible light-effect forwarding are optional Home
Assistant-only extensions. They were not found in the pinned Hubitat Room Lighting
surface and are excluded from the original-feature parity inventory.

## Architecture

One config entry owns one `RoomLightingController`. The controller normalizes the
entry's data and options, subscribes to the selected Home Assistant entities and
schedules, applies per-device/profile targets, and publishes state to its entities.
Logical activation, the activator's indicator, pause/latch state, and actual device
states remain separate. A private Home Assistant `Store`, keyed by config-entry ID,
serializes selected runtime flags, snapshots, deadlines, and eligible software-
transition state. Local tests exercise several reconstruction and fail-closed paths,
but not the complete real-restart timing matrix; deleting the entry also deletes that
snapshot.

Configuration is stored entirely in Home Assistant. No Hubitat connection or
credentials are required at runtime. Hubitat is only a behavioral reference for the
planned paired golden-master runs.

Configuration uses a hybrid UI. Home Assistant requires one config entry before it
can load a custom integration and register a sidebar panel, so the normal config
flow is used only to create the first inert room shell (or to run a reviewed Hubitat
import). After that, the admin-only **Room Lighting** sidebar page is the primary
multi-room workspace: it creates additional rooms, selects each room's controlled
entity scope, and provides the Hubitat-style mode table that config flows cannot
express cleanly. The entry's **Configure** action remains available for less-common
means, blockers, transitions, captures, and advanced behavior.

For an occupied-house installation, use the
[presence-required deployment runbook](docs/PRESENCE_REQUIRED_DEPLOYMENT.md). It
keeps installation, restart, service calls, and pilot-room cutover explicitly gated
on the homeowner being present.

## Requirements

- Home Assistant 2026.6.4 or newer (the automated HA-aware suite is pinned to and
  runs against 2026.6.4)
- A supported Home Assistant installation that permits custom integrations
- Existing Home Assistant entities for the lights, switches, sensors, covers, fans,
  buttons, and other devices a room should observe or control

## Installation

### Manual installation

1. Copy `custom_components/room_lighting` into the `custom_components` directory
   under the Home Assistant configuration directory.
2. Restart Home Assistant.

### HACS custom repository

1. In HACS, open **Custom repositories**.
2. Add `https://github.com/kidhasmoxy/auto-motion-lights` with the category
   **Integration**.
3. Find **Room Lighting**, install it, and restart Home Assistant.

This project is not in the default HACS catalog. Adding the repository explicitly is
required.

## Configure a room

1. Open **Settings > Devices & services**.
2. Select **Add integration**, search for **Room Lighting**, and start the flow.
3. Name the first room. Area and Home Mode are optional. This bootstrap is one
   screen, and the new room starts inert with no controlled devices or activation
   means.
4. Open the single **Room Lighting** sidebar entry. Its room list contains every
   Room Lighting room and its **+** button creates additional inert rooms without
   returning to Devices & services. Select the controlled entities for each room,
   pick any `input_select` or `select` as **Home Mode**, and save once to populate
   the mode table. Every mode then has independent Act, Off, Force, Type, activation
   target, preset-off target, motion stay, and contact stay settings for every
   device. Newly added devices begin with Act and Off disabled.
5. Open the entry's **Configure** action when needed to edit activation/turn-off
   means, blockers, individual default-profile device rows,
   captured targets, profiles, and time periods. **Capture into an existing profile**
   updates only that profile's Activation or preset Turn Off table from currently
   available stateful devices; other profile fields and uncaptured values remain.

The mode list is not fixed to `Away`, `Day`, `Evening`, and `Night`: values are
discovered from the selected Home Mode entity and arbitrary additional values can be
added. A value that is missing, newly introduced, unavailable, or deliberately left
unconfigured resolves to an inert profile and cannot activate devices, including
through a forced Activate action. To reproduce a vacancy-only mode such as the live
Kitchen or Upstairs `Night` setup, keep that mode configured, turn **Act** off, keep
**Off** on, and enable its motion stay.

Selecting an area during the first-room bootstrap only associates the room; it does
not arm the automation. **Refresh suggestions from the area** can be run explicitly
from the entry's Configure menu after devices are added to Home Assistant. That
operation is additive and never removes selections, recaptures existing targets, or
overwrites customized rows. Area refresh does not infer Hubitat Mode Lighting
tables, a mode entity, or exact legacy mode/profile mappings; those remain explicit
configuration/import-review work.

The GUI intentionally follows the Hubitat approach of separating controlled-device
settings, means to activate, means to turn off, restrictions/behavior, and profiles.
Home Assistant selectors are used throughout, so entity, area, time, condition, and
trigger choices are made in the normal Home Assistant UI.

Stateful controls and Home Assistant trigger-editor gestures can be configured to
toggle the room through the same logical toggle path as the `room_lighting.toggle`
action. Create Transition has one dedicated **Capture Transition Source (T)** step;
at execution, the destination is the normal Activation table selected by the current
default, mode, or time-period profile. There are no arbitrary endpoint selectors or
a reverse-direction option.

Hubitat imports start Paused and require device mapping plus explicit warning review.
The importer recognizes the observed Motion Lighting 1.6.5 `deviceList` export shape,
including arbitrary per-mode color-temperature, dimmer, and switch participation,
per-mode inactivity delays, additional off-only devices, lux thresholds, motion
blockers, mode adjustment, manual-off lockout, and level override. This is the shape
used by the six inspected legacy room apps; an imported room still cannot run until
it is reviewed and explicitly resumed. The saved import metadata contains a bounded,
redacted audit of warning context and unmapped group/field names and counts. It does
not retain raw unmapped values, source payloads, or credentials. Unknown private
fields remain warnings rather than being guessed, and exact imported behavior remains
subject to version-specific paired validation.

## Actions

| Action | Purpose |
| --- | --- |
| `room_lighting.activate` | Run normal room activation rules. |
| `room_lighting.turn_off` | Run the configured turn-off method and restrictions. |
| `room_lighting.toggle` | Choose activate or turn off from logical room state. |
| `room_lighting.test_activate` | Force the configuration flow's Activate test. |
| `room_lighting.test_turn_off` | Force the configuration flow's Turn Off test. |
| `room_lighting.enable` | Resume the Room Lighting automation. |
| `room_lighting.disable` | Pause both Activation and Turn Off for the room. |
| `room_lighting.evaluate` | Recalculate profile, timers, indicator, and all-off state. |
| `room_lighting.capture` | Capture current device values into an activation or off profile. |
| `room_lighting.stop_transition` | Stop an active software transition at its current values. |

`activate` and `turn_off` support an optional transition override. Their `force`
option bypasses room-level restrictions and current-state optimization, so it should
be used deliberately.

## Diagnostics and troubleshooting

From the Room Lighting config entry, choose **Download diagnostics**. The report
contains the normalized room configuration and a JSON-safe snapshot of controller
status. Room Lighting stores entity IDs, target values, trigger/condition definitions,
and timing choices but no credentials, so these fields are intentionally retained in
the report. Review them before sharing because entity IDs and room names can still be
personally revealing.

The Status sensor offers a smaller live view suitable for dashboards. For a behavior
disagreement, retain diagnostics plus the timestamped source event and downstream
service calls; final light state alone is not enough to establish parity.

## Parity and evidence gate

The [Hubitat Room Lighting parity matrix](docs/PARITY_MATRIX.md) is the release gate.
Every row distinguishes implementation/static inspection from live golden-master
evidence. Complete parity may only be claimed after all rows are marked **Proven**
against a declared Home Assistant, Hubitat, and device/driver support matrix with
retained traces. Until then, individual verified features may be described, but the
project must not advertise perfect emulation.

The companion [feature census](docs/HUBITAT_CENSUS.md) and machine-readable
`tests/golden_master/feature_inventory.json` form the working inventory of the
documented and pinned-version observed surface. Structural validation verifies
source metadata, feature-to-case mappings, case records, and proof-obligation shape;
it does not prove behavior. Every case is deliberately marked `unproven` until the
two-system harness retains matching traces and assertions. Obligations with a fixed
invariant additionally require retained literal assertions from each system as well
as a direct cross-system comparison.

Known open equivalence boundaries include Hubitat's remaining conditional
GUI/default details, exact timer/collision/restart policies, unobserved private legacy
exports, stateless button action/number semantics, physical-versus-digital event
provenance, and Zigbee group packet behavior. The current manual-off latch clears on
a real off-to-on event and can optionally clear on profile change; no manual-off
timeout is claimed.

Local contracts cover the HA-wide command-origin tracker, native fade routing for
normal Activation and conventional Turn Off, and terminal-only handling of discrete
switch/button targets during software transitions. Real integration provenance,
driver command/report behavior, and scheduler timing remain live-dependent.

The comparison protocol records equivalent configurations, initial state, timestamped
stimuli, timer transitions, downstream commands, logical/indicator state, final state,
versions, and repeat count on both platforms.

## Development

The repository includes pure-model, Home Assistant controller/config-flow, importer,
entity, timer/restart, catalog, and live-harness contract tests. Run them from the
repository root:

```powershell
uv sync --group dev
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m compileall -q custom_components tests tools
.venv\Scripts\ruff check .
.venv\Scripts\ruff format --check .
```

`pyproject.toml` pins the Home Assistant and tool versions used by this checkout;
`uv sync --group dev` creates or refreshes the local `.venv`. The integration is not
packaged or published to Python package indexes.

The manifest links to the published repository and issue tracker and identifies
`@kidhasmoxy` as the code owner. Home Assistant's official Hassfest checks are run
before publication.

These checks do not become parity evidence until the matching scenario is compared
with a live Hubitat trace. See the
[live golden-master harness](tools/live_golden_master/README.md) for the two-system
recording and assertion gate.

No live Home Assistant installation, config entry, device, or automation was changed
or behaviorally exercised while producing the current local evidence. Real Home
Assistant startup ordering, integration capability reports, device commands, and
event provenance therefore remain live validation work.

## License

Room Lighting is released under the [MIT License](LICENSE). Hubitat and Hubitat Room
Lighting are names of their respective owner; this project is an independent Home
Assistant integration.
