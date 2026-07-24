"""Constants for the Room Lighting integration."""

from __future__ import annotations

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "room_lighting"
NAME: Final = "Room Lighting"
VERSION: Final = "0.4.0"

CONFIG_ENTRY_VERSION: Final = 2
CONFIG_ENTRY_MINOR_VERSION: Final = 0
CONFIG_ENTRY_KIND_ROOT: Final = "root"
CONF_ENTRY_KIND: Final = "entry_kind"
CONF_GLOBAL_SETTINGS: Final = "global_settings"
ROOT_UNIQUE_ID: Final = "room_lighting_workspace"
SUBENTRY_TYPE_ROOM: Final = "room"

PLATFORMS: Final = [
    Platform.LIGHT,
    Platform.COVER,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SENSOR,
]

CONF_NAME: Final = "name"
CONF_AREA_ID: Final = "area_id"
CONF_CONTROLLED_ENTITIES: Final = "controlled_entities"
CONF_DEVICE_SETTINGS: Final = "device_settings"
CONF_CONTROL_AS: Final = "control_as"
CONF_ACTIVATION: Final = "activation"
CONF_TURN_OFF: Final = "turn_off"
CONF_BEHAVIOR: Final = "behavior"
CONF_ADVANCED: Final = "advanced"
CONF_PROFILES: Final = "profiles"
CONF_PROFILE_STRATEGY: Final = "profile_strategy"
CONF_MODE_ENTITY: Final = "mode_entity"
CONF_MODE_PROFILES: Final = "mode_profiles"
CONF_DAY_GROUPS: Final = "day_groups"
CONF_PERIODS: Final = "periods"
CONF_PERIOD_DAY_GROUPS: Final = "day_group_ids"
CONF_PERIOD_START_EVENT: Final = "start_event"
CONF_PERIOD_START_OFFSET: Final = "start_offset_seconds"
CONF_SCENE_TRANSITION: Final = "scene_transition"
CONF_IMPORT_METADATA: Final = "import_metadata"
CONF_INITIALLY_PAUSED: Final = "initially_paused"
CONF_ACTIVATION_BLOCKERS: Final = "activation_blockers"
CONF_OFF_BLOCKERS: Final = "off_blockers"

CONF_ACTIVATE: Final = "activate"
CONF_FORCE: Final = "force"
CONF_TARGET: Final = "target"
CONF_ACTIVATION_TARGETS: Final = "activation_targets"
CONF_OFF_TARGETS: Final = "off_targets"
CONF_BRIGHTNESS_PCT_ENTITY: Final = "brightness_pct_entity"
CONF_COLOR_TEMP_KELVIN_ENTITY: Final = "color_temp_kelvin_entity"

CONF_MOTION_ENTITIES: Final = "motion_entities"
CONF_CONTACT_ENTITIES: Final = "contact_entities"
CONF_CONTACT_CLOSE_ENTITIES: Final = "contact_close_entities"
CONF_ILLUMINANCE_ENTITIES: Final = "illuminance_entities"
CONF_ILLUMINANCE_BELOW: Final = "illuminance_below"
CONF_ILLUMINANCE_BELOW_ENTITY: Final = "illuminance_below_entity"
CONF_ILLUMINANCE_ABOVE: Final = "illuminance_above"
CONF_ILLUMINANCE_ABOVE_ENTITY: Final = "illuminance_above_entity"
CONF_SWITCH_ON_ENTITIES: Final = "switch_on_entities"
CONF_SWITCH_ON_PHYSICAL_ONLY: Final = "switch_on_physical_only"
CONF_SWITCH_OFF_ENTITIES: Final = "switch_off_entities"
CONF_SWITCH_OFF_PHYSICAL_ONLY: Final = "switch_off_physical_only"
CONF_LOCK_ENTITIES: Final = "lock_entities"
CONF_LOCK_LOCKED_ENTITIES: Final = "lock_locked_entities"
CONF_LOCK_UNLOCKED_ENTITIES: Final = "lock_unlocked_entities"
CONF_BUTTON_ENTITIES: Final = "button_entities"
CONF_TOGGLE_ENTITIES: Final = "toggle_entities"
CONF_TOGGLE_TRIGGERS: Final = "toggle_triggers"
CONF_ARRIVAL_ENTITIES: Final = "arrival_entities"
CONF_DEPARTURE_ENTITIES: Final = "departure_entities"
CONF_ACCELERATION_ENTITIES: Final = "acceleration_entities"
CONF_BOOLEAN_ENTITIES: Final = "boolean_entities"
CONF_MODE_VALUES: Final = "mode_values"
CONF_TIME: Final = "time"
CONF_TIME_EVENT: Final = "time_event"
CONF_SUN_OFFSET: Final = "sun_offset"
CONF_DAY_TIME: Final = "day_time"
CONF_DAY_TIME_EVENT: Final = "day_time_event"
CONF_DAY_SUN_OFFSET: Final = "day_sun_offset"
CONF_WEEKDAYS: Final = "weekdays"
CONF_BUTTON_TRIGGERS: Final = "button_triggers"
CONF_CUSTOM_TRIGGERS: Final = "custom_triggers"
CONF_DO_NOT_ACTIVATE: Final = "do_not_activate"
CONF_DO_NOT_TURN_OFF: Final = "do_not_turn_off"

CONF_ANY_MOTION_ENTITIES: Final = "any_motion_entities"
CONF_ALL_MOTION_ENTITIES: Final = "all_motion_entities"
CONF_MOTION_STAY_SECONDS: Final = "motion_stay_seconds"
CONF_ANY_CONTACT_ENTITIES: Final = "any_contact_entities"
CONF_ANY_CONTACT_OPEN_ENTITIES: Final = "any_contact_open_entities"
CONF_ALL_CONTACT_ENTITIES: Final = "all_contact_entities"
CONF_CONTACT_STAY_SECONDS: Final = "contact_stay_seconds"
CONF_ELAPSED_SECONDS: Final = "elapsed_seconds"
CONF_ELAPSED_FROM: Final = "elapsed_from"
CONF_ELAPSED_ENTITY: Final = "elapsed_entity"
CONF_ELAPSED_ENTITY_UNIT: Final = "elapsed_entity_unit"

CONF_ACTIVATION_CONDITIONS: Final = "activation_conditions"
CONF_OFF_CONDITIONS: Final = "off_conditions"
CONF_ACTIVATION_TRIGGERS: Final = "activation_triggers"
CONF_OFF_TRIGGERS: Final = "off_triggers"
CONF_DISABLE_ACTIVATION_TRIGGERS: Final = "disable_activation_triggers"
CONF_ENABLE_ACTIVATION_TRIGGERS: Final = "enable_activation_triggers"
CONF_DISABLE_OFF_TRIGGERS: Final = "disable_off_triggers"
CONF_ENABLE_OFF_TRIGGERS: Final = "enable_off_triggers"
CONF_CAPTURE_TRIGGERS: Final = "capture_triggers"

CONF_PRESENCE_ENTITIES: Final = "presence_entities"
CONF_TIME_START: Final = "time_start"
CONF_TIME_END: Final = "time_end"
CONF_MANUAL_OFF: Final = "manual_off"
CONF_PREEXISTING_ON: Final = "preexisting_on"
CONF_STAYS_PENDING: Final = "stays_pending"
CONF_CUSTOM_CONDITIONS: Final = "custom_conditions"

CONF_ACTIVATION_DELAY: Final = "activation_delay"
CONF_OFF_DELAY: Final = "off_delay"
CONF_FADE_SECONDS: Final = "fade_seconds"
CONF_USE_TRANSITION_FOR_ACTIVATION: Final = "use_transition_for_activation"
CONF_TRANSITION_MODE: Final = "transition_mode"
CONF_TRANSITION_SECONDS: Final = "transition_seconds"
CONF_TRANSITION_INTERVAL: Final = "transition_interval"
CONF_OFF_TRANSITION_SECONDS: Final = "off_transition_seconds"
CONF_OFF_TRANSITION_INTERVAL: Final = "off_transition_interval"
CONF_OFF_TRANSITION_STOP_ENTITY: Final = "off_transition_stop_entity"
CONF_OFF_METHOD: Final = "off_method"
CONF_ACTIVATE_EVEN_IF_PARTIAL: Final = "activate_even_if_partial"
CONF_TURN_OFF_EVEN_IF_PARTIAL: Final = "turn_off_even_if_partial"
CONF_ACTIVATE_ONLY_TRIGGERING_SWITCH: Final = "activate_only_triggering_switch"
CONF_FORCE_ALL: Final = "force_all"
CONF_MANUAL_OFF_LOCKOUT: Final = "manual_off_lockout"
CONF_MANUAL_OFF_RESET_ON_PROFILE_CHANGE: Final = "manual_off_reset_on_profile_change"
CONF_MANUAL_LEVEL_OVERRIDE: Final = "manual_level_override"
CONF_MANUAL_LEVEL_PHYSICAL_ONLY: Final = "manual_level_physical_only"
CONF_WAIT_FOR_BOTH: Final = "wait_for_both"
CONF_BLOCK_WHILE_STAYS_PENDING: Final = "block_while_stays_pending"
CONF_PRESERVE_PREEXISTING_ON: Final = "preserve_preexisting_on"
CONF_ADJUST_ON_PROFILE_CHANGE: Final = "adjust_on_profile_change"
CONF_INDICATOR: Final = "indicator"
CONF_INDICATOR_ENTITIES: Final = "indicator_entities"
CONF_ALL_OFF_ENTITIES: Final = "all_off_entities"
CONF_GRACE_SECONDS: Final = "grace_seconds"
CONF_ACTIVATOR_IGNORE_ACTIVATION_CONDITIONS: Final = (
    "activator_ignore_activation_conditions"
)
CONF_ACTIVATOR_IGNORE_OFF_CONDITIONS: Final = "activator_ignore_off_conditions"
CONF_ACTIVATOR_GROUP_ON: Final = "activator_group_on"
CONF_CREATE_ACTIVATOR: Final = "create_activator"
CONF_CREATE_CAPTURE_DEVICE: Final = "create_capture_device"
CONF_ACTIVATOR_NAME: Final = "activator_name"
CONF_ACTIVATOR_TYPE: Final = "activator_type"
CONF_ZIGBEE_GROUP_ENTITY: Final = "zigbee_group_entity"
CONF_ZIGBEE_GROUP_MEMBERS: Final = "zigbee_group_members"

ACTIVATOR_TYPE_SWITCH: Final = "switch"
ACTIVATOR_TYPE_DIMMER: Final = "dimmer"
ACTIVATOR_TYPE_BULB: Final = "bulb"
ACTIVATOR_TYPE_FULL: Final = "full"
ACTIVATOR_TYPE_SHADE: Final = "shade"
ACTIVATOR_TYPES: Final = [
    ACTIVATOR_TYPE_SWITCH,
    ACTIVATOR_TYPE_DIMMER,
    ACTIVATOR_TYPE_BULB,
    ACTIVATOR_TYPE_FULL,
    ACTIVATOR_TYPE_SHADE,
]

CONF_ENABLED: Final = "enabled"
CONF_FROM_PROFILE: Final = "from_profile"
CONF_TO_PROFILE: Final = "to_profile"
CONF_DURATION: Final = "duration"
CONF_INTERVAL: Final = "interval"
CONF_STOP_ENTITY: Final = "stop_entity"

PROFILE_DEFAULT: Final = "default"
PROFILE_TRANSITION_SOURCE: Final = "hubitat_transition_source"
PROFILE_MODE_INACTIVE: Final = "__mode_inactive__"
PROFILE_STRATEGY_DEFAULT: Final = "default"
PROFILE_STRATEGY_MODE: Final = "mode"
PROFILE_STRATEGY_PERIOD: Final = "period"

INDICATOR_LAST_COMMAND: Final = "last_command"
INDICATOR_ALL_ON: Final = "all_on"
INDICATOR_ANY_ON: Final = "any_on"
INDICATOR_ALL_SET: Final = "all_set"

OFF_METHOD_OFF: Final = "off"
OFF_METHOD_RESTORE: Final = "restore"
OFF_METHOD_PRESET: Final = "preset"

TRANSITION_NATIVE: Final = "native"
TRANSITION_STEPPED: Final = "stepped"

SERVICE_ACTIVATE: Final = "activate"
SERVICE_TURN_OFF: Final = "turn_off"
SERVICE_TOGGLE: Final = "toggle"
SERVICE_ENABLE: Final = "enable"
SERVICE_DISABLE: Final = "disable"
SERVICE_EVALUATE: Final = "evaluate"
SERVICE_TEST_ACTIVATE: Final = "test_activate"
SERVICE_TEST_TURN_OFF: Final = "test_turn_off"
SERVICE_STOP_TRANSITION: Final = "stop_transition"
SERVICE_CAPTURE: Final = "capture"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
ATTR_ROOM_ID: Final = "room_id"
ATTR_FORCE: Final = "force"
ATTR_TRANSITION: Final = "transition"
ATTR_PROFILE: Final = "profile"
ATTR_CAPTURE_OFF: Final = "capture_off"

STORAGE_VERSION: Final = 1
STORAGE_KEY_PREFIX: Final = f"{DOMAIN}.runtime"
ROOM_STORAGE_KEY_PREFIX: Final = f"{STORAGE_KEY_PREFIX}.room"
MIGRATION_STORAGE_VERSION: Final = 1
MIGRATION_STORAGE_KEY: Final = f"{DOMAIN}.migration"

SIGNAL_STATE_UPDATED: Final = f"{DOMAIN}_state_updated"
