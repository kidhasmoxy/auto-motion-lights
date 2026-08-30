# Install and test Auto Motion Lights

This guide installs the `auto_motion_lights` custom integration and its local
Home Assistant OS app, then creates a first live motion-light rule. Version 0.3.1
uses normal per-rule enablement: saving an enabled rule immediately activates it.
There is no separate arm step or expiring test mode.

## Install on Home Assistant OS

Use the integration and app from the same commit.

1. Copy `custom_components/auto_motion_lights` to
   `/config/custom_components/auto_motion_lights`.
2. Copy the contents of `addon/auto_motion_lights` to
   `/addons/auto_motion_lights`.
3. Restart Home Assistant Core.
4. Open **Settings > Devices & services > Add integration**, search for
   **Auto Motion Lights**, and select **Create workspace**.
5. Open **Settings > Apps > App store**, reload local apps if needed, install
   **Auto Motion Lights**, enable **Show in sidebar**, and start it.
6. Open **Auto Motion Lights** from the sidebar. The top status should say that
   the controller is ready and should show zero enabled rules before the first
   rule is created.

The integration creates a workspace device and status entity even with no rules,
so it is visible under **Settings > Devices & services > Auto Motion Lights**.

## Create a first motion-light rule

Choose one low-risk light for the first test and disable any other automation
that controls that same light.

1. Open the **Auto Motion Lights** sidebar page and leave **Existing rule** set
   to **New rule**.
2. Enter a name such as `Hallway motion`.
3. For a cautious setup, clear **Enabled** while building the rule. Selecting it
   before saving makes the rule live immediately.
4. Choose one **Area scope**. The output and sensor lists will filter to that
   area while preserving any previously saved item that needs repair.
5. Under **Controlled outputs**, select one light. Enable both **Act** and
   **Off** for it. Leave **Force** off initially. Optionally set an activation
   brightness percentage.
6. Under **Means to Activate**, choose **Motion sensors**, select the area's
   motion sensor, and leave the activation delay at zero for the first test.
7. Under **Means to Turn Off**, choose **Any motion becomes inactive**, select
   the same motion sensor, and set a short test delay such as 15 seconds.
8. Select **Validate draft**. Resolve any reported unavailable or overlapping
   output before saving.
9. Select **Enabled**, then select **Save rule**. The status should say
   **Saved and enabled. The rule is now live.**
10. Walk through the area. Confirm the selected light turns on, then stays off
    only after motion becomes inactive and the configured delay expires.
11. Select **Refresh events** to inspect the accepted event, origin, decision,
    and resulting operation.

To stop the rule, edit it, clear **Enabled**, and save. You can also open the
rule's device under **Settings > Devices & services > Auto Motion Lights** and
turn off its **Enabled** switch.

## Physical switches, apps, automations, Lutron, and Z-Wave

Switch entity state changes can come from a wall control, dashboard, app, voice
assistant, or automation. For a switch-state activation or turn-off input:

- **Any external event** accepts any non-controller state change.
- **Physical interaction only** accepts only explicit physical evidence supplied
  by Home Assistant or a supported provenance adapter. Missing context is
  **Unknown** and is ignored rather than guessed to be physical.

For a Lutron keypad or Z-Wave scene-capable control, prefer **Direct
button/device inputs**:

1. Choose the device.
2. Choose the exact gesture or button action Home Assistant exposes.
3. Select **Add to Activate** or **Add to Turn Off**.

Those direct events reliably represent the hardware gesture itself. They do not
universally establish that a later light state was caused by the gesture, so the
controller keeps gesture triggering separate from later state provenance.

## Simulator and troubleshooting

The simulator always sends zero device commands, even for an enabled saved rule.
Use it to verify matching, delays, blockers, and origin policies before a live
test.

If the sidebar page cannot load rules or catalogs:

1. Confirm the **Auto Motion Lights** app is started.
2. Confirm the **Auto Motion Lights** integration is loaded under
   **Settings > Devices & services**.
3. Restart the app after a Core restart.
4. Hard-refresh the browser page.
5. Check Home Assistant logs for `auto_motion_lights` and the app log for an
   administrator-ingress or Core API error.

If a command target becomes unavailable or a service call fails, the rule records
the error and does not send the remaining unsafe batch. Fix the entity, disable
and re-enable the rule if desired, then test again.

## Remove this test build

1. Disable all rules or stop the Auto Motion Lights app.
2. Remove the **Auto Motion Lights** integration entry.
3. Uninstall the app.
4. Remove `/config/custom_components/auto_motion_lights` and
   `/addons/auto_motion_lights` if a complete manual cleanup is needed.
