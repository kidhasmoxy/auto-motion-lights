# 0.3.x to 0.4.0 migration

Room Lighting 0.4.0 replaces one config entry per room with one application entry
and one room config subentry per room. Migration runs during integration setup,
before a room controller is started.

## Before upgrading

1. Create a full Home Assistant backup and verify that Home Assistant lists it as
   usable.
2. Record the installed Room Lighting version and current room/entity IDs.
3. Pause imported or otherwise high-risk rooms if they are not already paused.
4. Upgrade only while someone is present to observe Home Assistant startup and the
   controlled devices.

The conversion is one-way. Room Lighting 0.3.x cannot read the new subentry layout.
To downgrade, restore the pre-upgrade Home Assistant backup; do not install old code
over a successfully migrated configuration.

## What the migrator does

The migrator builds and validates a complete plan before mutating config entries:

- It detects all legacy `room_lighting` room entries.
- It selects one existing entry as the singleton application root, or resumes an
  already-created root.
- It converts each legacy room to a `room` config subentry.
- It keeps the legacy config-entry ID as the stable room ID and subentry unique ID.
- It preserves the complete normalized room configuration, including unavailable
  entity IDs, mode mappings, profile tables, import metadata, and paused defaults.
- It copies persisted controller snapshots from config-entry keys to stable room
  keys and verifies each copy before cleaning the old record.
- It adds root-plus-room-subentry associations to the existing entity/device
  registry records without changing their unique IDs or entity IDs.
- It verifies all planned rooms before removing secondary legacy entries.
- It records a small migration journal so startup can safely resume final cleanup
  after interruption.

No migration step sends device commands, enables a room, or resumes a paused room.

## Safe-abort behavior

Migration stops before controllers load when it finds data it cannot identify
unambiguously, including:

- More than one competing root entry.
- Duplicate stable room IDs or subentry IDs.
- A legacy room with a missing name, malformed controlled-entity list, or corrupt
  profile structure.
- A partially migrated record that conflicts with the verified journal.
- A snapshot copy that cannot be verified.

Duplicate display titles are allowed because stable room IDs, not titles, identify
rooms. Missing or currently unavailable Home Assistant entities are also retained;
they are not treated as corrupt data.

When migration aborts, Room Lighting controllers do not start. Inspect the Home
Assistant log, keep the backup intact, and resolve the reported conflict instead of
deleting entries or storage records manually.

## After upgrading

While the homeowner is present:

1. Confirm **Settings > Devices & services** shows one Room Lighting application
   entry.
2. Open the Room Lighting sidebar and verify that every legacy room appears once.
3. Verify each room's controlled entities, Home Mode mappings, profiles, periods,
   paused state, latches, and import warnings before issuing a test command.
4. Confirm existing room entity IDs and dashboard references still resolve.
5. Reload the root entry and review logs for duplicate controllers, migration
   warnings, failed unloads, or registry errors.
6. Restart Home Assistant once and verify persisted pause/latch/timer/snapshot state.
7. Keep the pre-upgrade backup until the installation has completed a monitored
   activation-to-turn-off cycle for every migrated room.

The old `config_entry_id` action field remains accepted as a compatibility alias.
Existing calls should continue working because the legacy entry ID became the room's
stable ID. New automations should use `room_id`.
