# Presence-required Home Assistant deployment

This runbook is intentionally **not executed unattended**. Deployment, restart,
entity creation, service calls, and production-room cutover wait until the homeowner
is present and can observe the house.

## 1. Preflight without changing runtime state

1. Confirm Home Assistant is at least `2026.6.4` and record its exact version.
2. Download a fresh Home Assistant backup and verify that it is listed as usable.
3. Record the current `custom_components` contents and confirm whether an older
   `room_lighting` directory exists.
4. Run the repository's full test, compile, lint, formatting, JSON, and
   golden-manifest validation checks.
5. Choose a daytime observation window and one low-risk pilot room. Do not begin
   immediately before sleep or when nobody can monitor the result.

## 2. Install while the homeowner is present

1. Install only `custom_components/room_lighting`, either by copying that directory
   into Home Assistant's configuration directory or by adding
   `https://github.com/kidhasmoxy/auto-motion-lights` to HACS as a custom
   **Integration** repository. It is not in the default HACS catalog.
2. Validate configuration before restart using the mechanism supported by that Home
   Assistant installation.
3. Restart Home Assistant once and watch startup logs for the complete boot, not only
   the first successful HTTP response.
4. Confirm existing automations and critical house devices have recovered before
   adding a Room Lighting entry.

## 3. Isolated smoke test

1. Create a temporary room using only disposable Home Assistant helpers or virtual
   devices.
2. Exercise normal Activate, Turn Off, service and configured toggle triggers, test
   buttons, Pause, timers, existing-profile Activation/preset-Off capture, dedicated
   Transition Source (`T`) capture to the runtime active target, reload, and restart
   restoration.
3. Download diagnostics and confirm there are no command failures, leaked secrets,
   orphaned timers, or unexpected target entities.
4. Remove the temporary entry after the smoke test.

## 4. Pilot-room cutover

1. Create or import the pilot room. Imports start Paused and require an explicit
   mapping/warning review. Confirm the saved audit contains only bounded, redacted
   warning context and unmapped group/field names and counts, never raw source values
   or credentials.
2. Verify every controlled entity, Act/Off/Force row, target, means, blocker, stay,
   profile, Day Group, period, Activator, and indicator while it is still Paused.
3. Avoid concurrent control: pause or disable the old automation only when the new
   entry is ready to be enabled.
4. Enable the new entry, run a bounded sequence of occupied/vacant/manual/light-level
   tests, and retain logs and diagnostics.
5. Observe through at least one complete activation-to-turn-off cycle before moving
   another room.

## 5. Stop and roll back on any unexpected command

1. Pause the affected Room Lighting entry immediately.
2. Re-enable the previous known-good automation for that room.
3. If the integration itself is unstable, remove or move only the
   `custom_components/room_lighting` directory and restart Home Assistant.
4. Restore the pre-deployment backup only if the narrower rollback is insufficient.
5. Preserve the event/command trace and diagnostics before retrying.

## 6. Parity evidence

Production cutover and parity proof are separate decisions. A pilot may be useful
without proving complete parity. The project must continue to report that no case is
Proven until paired Hubitat and Home Assistant evidence satisfies every mapped proof
obligation for every authoritative feature and declared support-matrix variant.
Optional HA-only fan-percentage and light-effect extensions are validated separately
and are outside that original-feature inventory.
