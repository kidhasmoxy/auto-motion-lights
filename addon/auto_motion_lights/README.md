# Auto Motion Lights add-on

This is the experimental Home Assistant Supervisor app for the Hubitat
auto-motion-lights parity project. It starts **unarmed** and observation-only.
An administrator may deliberately arm one saved rule for a maximum 15-minute
Command Pilot lease after confirming the exact rule name, a verified backup,
and that the old controller is disarmed. This is a supervised device-validation
surface, not a production controller or a parity claim.

The app reads a sanitized, capability-filtered entity catalog from the new
`auto_motion_lights` integration, edits selector-based shadow-rule drafts, and
can run its pure shadow simulator. It can also display a bounded, manually
refreshed history of real Home Assistant state changes observed by the passive
shadow reducer. The native integration owns the separate, fail-closed command
bridge; the app itself never calls Home Assistant services. The existing
`room_lighting` integration remains untouched as the rollback boundary.

The manifest grants only `homeassistant_api`. No config, share, host, network,
USB, privileged, or full-access mappings are requested. Supervisor ingress
handles authentication; the server also accepts only Supervisor's ingress proxy
or localhost health-check traffic. The Supervisor token stays on the server and
is never sent to the browser. Every catalog/rule/simulation request forwards the
Supervisor-authenticated user ID to the integration, which independently verifies
that the actual ingress user is still a Home Assistant administrator.

Available UI behavior in this slice:

- browse outputs and sensors by Hubitat-style capability, area, and name;
- retain unavailable or otherwise invalid prior selections in a repair lane;
- create, validate, update, and delete shadow rules with revision checks;
- inspect and repair shadow rules returned by the native Home Assistant API;
- choose supported direct button/device inputs as Activate or Turn Off means;
  other advanced Home Assistant trigger definitions and fields are preserved
  without exposing a raw editor;
- configure manual-turn-off lockout and manual-level override detection with an
  explicit origin policy and per-light Activation level;
- simulate state or level events with an explicit physical, dashboard/app, voice,
  automation, Activator, digital, unknown, or controller origin;
- build and run a plain-language timeline by queuing events, simulator-only
  pause/latch changes, and clock advances to inspect ordered state, timer,
  decision, and effect traces;
- inspect independent pause, Activation-disabled, Turn-Off-disabled, manual-off,
  and manual-level runtime state in plain-language results;
- view a plain-language decision and an optional technical trace.
- manually refresh recent real state-change and shadow timer observations without
  polling or exposing raw Home Assistant event payloads.
- arm exactly one eligible saved rule for a non-persistent 15-minute pilot, see
  expiry/count/error status, and disarm it immediately from a persistent red
  safety panel.

Pause and latch rows affect only the current virtual replay. They do not change a
saved rule. The only live-control endpoints are the exact pilot status, arm, and
disarm resources described below.

The live observer schedules per-rule Home Assistant wake-ups for pending reducer
deadlines. The reducer and simulator always emit inert proposals. Only the
separate, explicitly armed pilot bridge can translate a selected rule's later
proposals into `light`, `switch`, or `input_boolean` service calls. A private atomic checkpoint
retains matching rules' logical state, manual latches, and named timer deadlines
across a Home Assistant restart or clean reload. Current entity truth is always
freshly seeded; live gates and recent history reset. Malformed or
revision-mismatched rules start cold without blocking valid rules. Contextless
device reports remain `Unknown` rather than being guessed to be physical. A
generic Home Assistant user or parent context is displayed only as a derived
causality hint because it does not prove dashboard, automation, voice, or physical
control. Selected illuminance sensors also use Home Assistant's filtered
same-value report listener. Their finite nonnegative lux values are visible in
shadow history and match strict below-Activation and above-Turn-Off thresholds.
Equality and repeated-report policy remain provisional pending paired evidence;
static Home Assistant `event` and `device` triggers now attach in-process as
direct shadow Activation or Turn Off inputs. State, numeric-state, time, sun,
templated, and action-shaped configurations fail closed. Direct inputs never
establish physical provenance for later entity state changes.

Rule writes are limited to the documented `/auto_motion_lights/rules` resources;
the proxy rejects query-string variants on rule reads and writes and only allows
the documented catalog, direct-input picker (`/api/trigger-devices` and
`/api/device-triggers`), events, rules, and simulator routes;
the proxy cannot reach arbitrary Home Assistant services or actions. Its only
mutating live-control routes are exact per-rule pilot arm/disarm resources. Core
independently requires an administrator, a short-lived one-use challenge, the
current rule revision/name, and all acknowledgements. Delete requires the exact
rule name and current revision.

## Local smoke test

Set `AML_DEV_MODE=1` and `AML_DEV_USER_ID=qa-admin` only for local UI testing.
Without that explicit development switch, localhost can reach `/health` but not
the UI or APIs.

```text
python server.py
GET /health       -> 200
GET /api/status   -> JSON with mode=command-pilot-capable and controller=default-unarmed
GET /api/catalog  -> 503 outside Supervisor; filtered catalog when installed
GET /api/trigger-devices?limit=100 -> filtered supported direct-input devices
GET /api/device-triggers?device_id={id} -> revision-bound, presentation-only choices
GET /api/rules    -> 503 outside Supervisor; full shadow rules and revisions when installed
GET /api/events   -> bounded real-event shadow history when installed
GET /api/pilot   -> current ephemeral pilot state and per-rule arm challenges
POST /api/rules/validate -> validate a selector draft
POST /api/rules  -> create a shadow rule
PUT /api/rules/{id} -> update with expected_revision
DELETE /api/rules/{id} -> delete with exact confirm_name and expected_revision
POST /api/simulate -> pure shadow evaluation when installed
POST /api/rules/{id}/pilot/arm -> exact, acknowledged one-rule pilot arm
POST /api/rules/{id}/pilot/disarm -> immediate confirmed disarm and quiescence
POST /anything-else -> 405; no arbitrary service/action proxy exists
```

From the repository root, `node tools/qa_addon_direct_picker.mjs` runs a real
headless-Chrome round trip through area, device, gesture, validation, save,
reload, pilot arm, visible emergency Disarm, and pilot disarm using a local Home
Assistant API double. It requires an installed
Chromium-family browser and never contacts or mutates a production Home Assistant
instance.
