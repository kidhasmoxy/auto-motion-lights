# Auto Motion Lights v2 guarded-pilot deployment

This runbook is for a Home Assistant OS test of the new `auto_motion_lights`
integration and its Supervisor app. It starts with a fully unarmed observation
test and permits a separate, deliberately bounded command pilot only after the
backup and controller checks below. It is not a production cutover or a claim of
complete Hubitat parity.

The reducer always produces inert proposals. A separate runtime-only pilot bridge
can translate proposals for one explicitly armed rule into Home Assistant service
calls for `light`, `switch`, and `input_boolean` targets. Arming expires after 15
minutes and is forgotten on reload, restart, unload, command failure, or explicit
disarm. Cover and button commands are not supported by this pilot.

Perform the test while somebody is present to observe Home Assistant and the
affected area. Do not begin before sleep or during an interval when a lighting
failure would be unsafe.

## Prerequisites and backup

1. Confirm the Home Assistant OS/Core version is `2026.6.4` or newer and record
   the exact version, the installed version of any old lighting component, and
   the current relevant automations.
2. Create a full Home Assistant backup and verify it is listed as usable before
   changing anything. Keep a second copy away from the Home Assistant host.
3. Record the existing `custom_components` directory, config entries, helpers,
   dashboard references, and any old component configuration/export that may be
   useful for recovery.
4. Keep the old component installed and its configuration intact. If it is truly
   unused, disable its config entry or pause its rooms/automations for the test;
   do not delete its configuration until v2 has completed acceptance and the
   backup restore has been rehearsed.
5. Do not use the repository's current public `main` branch for this test. As of
   2026-08-29, the v2 files exist only in the local development worktree and the
   public branch still packages the legacy integration. A published v2 commit or
   release must be verified before the repository URL is a valid install source.

## Install alongside the old component

Choose one source for each artifact. Do not mix different revisions of the
integration and add-on.

### Published repository (not available yet)

Do not add the current repository to HACS for v2. HACS supports one integration
directory per integration repository, while this development checkout still
contains both the legacy `room_lighting` integration and v2. A future v2-only
release artifact or repository split is required before HACS installation is a
supported path.

After a v2 commit is published and its repository layout is validated, the same
repository URL can be added under **Settings > Apps > Install app > Repositories**
for the Supervisor app. Until then, use the local procedure below for both
artifacts.

### Local Home Assistant OS test

1. Copy `custom_components/auto_motion_lights` to
   `/config/custom_components/auto_motion_lights` on the Home Assistant host.
2. Copy the *contents* of `addon/auto_motion_lights` to
   `/addons/auto_motion_lights` on the Home Assistant OS host. The `/addons`
   directory is separate from `/config`. In the app store, reload local apps,
   then install and start **Auto Motion Lights**.
3. Restart Home Assistant once after installing the custom integration. Watch the
   full startup log and then open the add-on ingress panel.

The old custom-component directory may remain in place. Never overwrite it with
the v2 directory: the domains are separate (`room_lighting` and
`auto_motion_lights`).

## Phase 1: unarmed smoke test

1. In **Settings > Devices & services**, add **Auto Motion Lights** and create
   its singleton workspace. Confirm it loads without setup, HTTP-view, or storage
   errors.
2. In the app ingress panel, confirm the Command Pilot section reports
   **Disarmed**. Do not enter the confirmation name or select the acknowledgements.
3. Create one disposable rule using disposable helpers or non-controlling test
   entities. Save, reload, edit, and delete/recreate it to confirm catalog access,
   administrator access, revision checking, and restart continuity.
4. Run single-event and timeline simulations, including a motion/input event,
   timer advance, pause/latch change, and manual-origin event. Confirm the result
   contains decisions/traces but no executed effects.
5. Optionally attach a real low-risk room only as a passive observation rule.
   Compare the shadow trace with actual state changes. Do not enable a second
   controller for the room and do not treat matching end states as behavioral
   parity proof.
6. Restart the app and reload/restart Home Assistant once. Confirm the integration
   comes back, the app remains reachable, the pilot is disarmed, and no
   light/device received a command from v2.

Acceptance for this test is limited to: successful installation, authenticated
ingress access, rule/simulation behavior, passive event observation, clean
reload/restart, and zero v2 device service/action calls while unarmed.

## Phase 2: one-room command pilot

Do not start this phase unless Phase 1 passed and all of the following are true:

- the verified full backup still exists off-host;
- the old component and every other automation/controller for the pilot outputs
  are disabled or confirmed unused;
- the saved rule controls only low-risk `light`, `switch`, or `input_boolean`
  entities and no other v2 rule claims the same output;
- somebody is physically present with the Home Assistant app open and can use the
  immediate **Disarm** button;
- no delayed shadow timer from before arming is expected—the runtime cold-resets
  the selected rule at arm time as an additional guard.

1. Save and re-open the one pilot rule. Confirm its Act, Off, Force, activation
   levels, means, delays, blockers, and origin policies.
2. In **COMMAND PILOT**, select that saved rule. Type its exact current name and
   acknowledge live commands, the disabled old controller, and the verified
   backup. Arm once; the UI must show an expiry no more than 15 minutes away.
3. Trigger one normal activation. Confirm only the configured Act participants
   are called, already-matching unforced devices are skipped, and Force devices
   still receive their command.
4. Trigger one normal Turn Off. Confirm only the configured Off participants are
   called and the configured delay/blockers are honored.
5. While still observing, use a physical wall control and then a dashboard/app
   control in separate runs. Confirm exact v2 command contexts are reported as
   controller-originated and the dashboard/app report retains its user context.
   Unmatched contextless state reports intentionally remain `Unknown`; the pilot
   no longer uses a matching target state to guess they came from v2. A Lutron or
   Z-Wave scene/button gesture may be used directly as an Activate or Turn Off
   means, but it does not by itself prove the cause of a later entity state change.
   Consequently, do not treat a `physical_only` raw-state policy as proven unless
   this device/integration supplies explicit evidence in the trace.
6. Press **Disarm** before the lease expires. Confirm the UI reports quiescence,
   then repeat one trigger and verify it records a proposal but sends no command.
7. Reload the integration or restart Home Assistant and verify the pilot is still
   disarmed. Arming must never survive either operation.

Stop immediately and disarm on any unexpected target, duplicate command, incorrect
manual-control classification, missing/unavailable entity, or service error. A
service error automatically disarms the bridge, but the operator must still inspect
the resulting device states.

Acceptance for this phase is only a bounded functional-pilot result for the chosen
rule and devices. The 111-feature inventory and paired Hubitat golden-master cases
remain the parity release gate.

## Rollback

Stop immediately on an unexpected command, startup error, or concern about the
old automation:

1. Press **Disarm** and wait until the UI reports disarmed/quiescent.
2. Stop or uninstall the Auto Motion Lights app.
3. Disable the Auto Motion Lights config entry and confirm its logs no longer
   show active shadow processing.
4. Remove only `custom_components/auto_motion_lights` and/or
   `addons/auto_motion_lights` if a clean uninstall is needed; leave the old
   component and its configuration untouched.
5. Re-enable or resume the old known-good component/automation and observe one
   expected cycle.
6. Preserve logs, diagnostics, rule exports, and the observed timeline before
   retrying. Restore the verified full backup if config or storage state cannot
   be cleanly recovered.

Do not delete the old component configuration, helpers, automations, or the
backup merely because the pilot succeeds. A production cutover needs a separate
reviewed migration, command-safety, soak, and parity-acceptance plan.

## Installation references

- [Home Assistant local app testing](https://developers.home-assistant.io/docs/apps/testing/)
  documents `/addons` as the HAOS local app repository.
- [Home Assistant custom integration structure](https://developers.home-assistant.io/docs/creating_component_index/)
  documents `<config_dir>/custom_components`.
- [HACS integration requirements](https://www.hacs.xyz/docs/publish/integration/)
  require one integration directory per repository.
