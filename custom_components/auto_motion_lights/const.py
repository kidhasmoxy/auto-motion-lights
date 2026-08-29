"""Constants for Auto Motion Lights v2."""

from __future__ import annotations

DOMAIN = "auto_motion_lights"
NAME = "Auto Motion Lights"
VERSION = "0.2.0"

ROOT_UNIQUE_ID = "auto_motion_lights_workspace"
SUBENTRY_TYPE_RULE = "rule"
SCHEMA_VERSION = 1

CONF_NAME = "name"
CONF_AREA_IDS = "area_ids"
CONF_CONTROLLED_ENTITIES = "controlled_entities"
CONF_ACTIVATE_ENTITIES = "activate_entities"
CONF_OFF_ENTITIES = "off_entities"
CONF_FORCE_ENTITIES = "force_entities"
CONF_DEVICE_ROWS = "device_rows"

CONF_ACTIVATION_MOTION_ENTITIES = "activation_motion_entities"
CONF_ACTIVATION_CONTACT_OPEN_ENTITIES = "activation_contact_open_entities"
CONF_ACTIVATION_ILLUMINANCE_ENTITIES = "activation_illuminance_entities"
CONF_ACTIVATION_ILLUMINANCE_BELOW = "activation_illuminance_below"
CONF_ACTIVATION_PRESENCE_ENTITIES = "activation_presence_entities"
CONF_ACTIVATION_SWITCH_ON_ENTITIES = "activation_switch_on_entities"
CONF_ACTIVATION_SWITCH_OFF_ENTITIES = "activation_switch_off_entities"
CONF_ACTIVATION_TRIGGERS = "activation_triggers"
CONF_ACTIVATION_DELAY = "activation_delay"
CONF_DO_NOT_ACTIVATE = "do_not_activate"

CONF_TURN_OFF_MOTION_ENTITIES = "turn_off_motion_entities"
CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES = "turn_off_contact_closed_entities"
CONF_TURN_OFF_ILLUMINANCE_ENTITIES = "turn_off_illuminance_entities"
CONF_TURN_OFF_ILLUMINANCE_ABOVE = "turn_off_illuminance_above"
CONF_TURN_OFF_PRESENCE_ENTITIES = "turn_off_presence_entities"
CONF_TURN_OFF_SWITCH_ON_ENTITIES = "turn_off_switch_on_entities"
CONF_TURN_OFF_SWITCH_OFF_ENTITIES = "turn_off_switch_off_entities"
CONF_TURN_OFF_TRIGGERS = "turn_off_triggers"
CONF_TURN_OFF_DELAY = "turn_off_delay"
CONF_ELAPSED_TURN_OFF = "elapsed_turn_off"
CONF_ELAPSED_FROM = "elapsed_from"
CONF_ALL_MOTION_STAY_ENTITIES = "all_motion_stay_entities"
CONF_MOTION_STAY = "motion_stay"
CONF_BLOCK_WHILE_STAYS_PENDING = "block_while_stays_pending"
CONF_BLOCK_WHILE_MOTION_ACTIVE = "block_while_motion_active"
CONF_BLOCKING_MOTION_ENTITIES = "blocking_motion_entities"
CONF_TURN_OFF_EVEN_IF_PARTIAL = "turn_off_even_if_partial"
CONF_TURN_OFF_BLOCK_ON_ENTITIES = "turn_off_block_on_entities"
CONF_ALL_OFF_ENTITIES = "all_off_entities"

CONF_ACTIVATION_SWITCH_ON_ORIGIN = "activation_switch_on_origin"
CONF_ACTIVATION_SWITCH_OFF_ORIGIN = "activation_switch_off_origin"
CONF_TURN_OFF_SWITCH_ON_ORIGIN = "turn_off_switch_on_origin"
CONF_TURN_OFF_SWITCH_OFF_ORIGIN = "turn_off_switch_off_origin"
CONF_MANUAL_OFF_ORIGIN = "manual_off_origin"
CONF_MANUAL_OFF_LOCKOUT = "manual_off_lockout"
CONF_MANUAL_LEVEL_ORIGIN = "manual_level_origin"
CONF_MANUAL_LEVEL_OVERRIDE = "manual_level_override"
CONF_ACTIVATION_LEVELS = "activation_levels"

CONF_SHADOW_ONLY = "shadow_only"
CONF_COMMANDS_ENABLED = "commands_enabled"
CONF_SCHEMA_VERSION = "schema_version"
CONF_RULE_ID = "rule_id"

ORIGIN_POLICY_ANY_EXTERNAL = "any_external"
ORIGIN_POLICY_PHYSICAL_ONLY = "physical_only"
ORIGIN_POLICIES = [ORIGIN_POLICY_ANY_EXTERNAL, ORIGIN_POLICY_PHYSICAL_ONLY]

ELAPSED_FROM_FIRST = "first"
ELAPSED_FROM_LAST = "last"
ELAPSED_FROM_OPTIONS = [ELAPSED_FROM_FIRST, ELAPSED_FROM_LAST]

CONTROLLED_DOMAINS = ["light", "switch", "input_boolean", "cover", "button"]
STATEFUL_DOMAINS = ["switch", "input_boolean", "light"]
MOTION_DEVICE_CLASSES = ["motion", "occupancy"]
CONTACT_DEVICE_CLASSES = ["door", "garage_door", "opening", "window"]
