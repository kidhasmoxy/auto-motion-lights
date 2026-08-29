# Auto Motion Lights app

This Home Assistant Supervisor app is the administrator-facing rule editor for
the `auto_motion_lights` custom integration. The app uses Supervisor ingress and
Home Assistant's own area, device, entity, and device-trigger catalogs, so users
choose devices instead of editing configuration JSON.

Enabled saved rules are live. They can call only `turn_on` and `turn_off` for
`light`, `switch`, and `input_boolean` entities selected by that rule. Disabled
rules do not issue commands. The integration rejects enabled rules that share a
controlled output, rechecks target availability and rule revision immediately
before dispatch, serializes commands, and attaches exact Home Assistant command
contexts so its own state reports are not mistaken for physical interaction.

The app itself cannot proxy arbitrary Home Assistant service calls. It only
forwards the allowlisted catalog, rule, direct-input, status, event-history, and
simulation resources. The Supervisor token stays server-side, and Core
independently verifies the ingress administrator identity.

## What the page provides

- Normal create, edit, enable/disable, and delete controls for each rule.
- Area-filtered output, motion, contact, illuminance, presence, switch, blocker,
  and all-off selectors.
- Per-output Act, Off, Force, and activation-brightness choices.
- Motion, contact, presence, illuminance, switch-state, elapsed-time, delay, and
  blocking behavior.
- Direct Lutron, Z-Wave, and other Home Assistant device-trigger gestures as
  independent Activate or Turn Off inputs.
- Explicit physical-only or any-external policies for state-change inputs and
  manual-control latches. Unknown provenance fails closed for physical-only.
- A command-free simulator and timeline.
- Current enabled-rule, command-count, and error status plus recent controller
  events.

Direct button/device gestures prove that the gesture itself occurred at the
device. They do not universally prove that a later light or switch state change
was caused by that gesture. App, dashboard, voice, and automation changes remain
separate provenance classes when Home Assistant supplies that context.

## API surface

```text
GET /health
GET /api/status
GET /api/controller-status
GET /api/catalog
GET /api/trigger-devices
GET /api/device-triggers
GET /api/rules
GET /api/events
POST /api/rules/validate
POST /api/rules
PUT /api/rules/{id}
DELETE /api/rules/{id}
POST /api/simulate
```

Any unlisted resource is rejected. See the repository's
`docs/V2_TEST_DEPLOYMENT.md` for installation and a first-rule walkthrough.
