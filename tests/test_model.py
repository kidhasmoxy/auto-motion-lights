"""Unit tests for the Home Assistant-independent behavior model."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

MODEL_PATH = (
    Path(__file__).parents[1] / "custom_components" / "room_lighting" / "model.py"
)
SPEC = importlib.util.spec_from_file_location("room_lighting_model", MODEL_PATH)
assert SPEC is not None and SPEC.loader is not None
model = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = model
SPEC.loader.exec_module(model)


@dataclass
class FakeState:
    """Small StateLike implementation."""

    entity_id: str
    state: str
    attributes: dict[str, Any] = field(default_factory=dict)


class NormalizeConfigTests(unittest.TestCase):
    """Configuration defaulting and cleanup tests."""

    def test_normalize_is_independent_and_deduplicates_entities(self) -> None:
        raw = {
            "name": "Living room",
            "controlled_entities": ["light.a", "light.a", "switch.b"],
            "behavior": {"off_delay": 30},
            "device_settings": {"light.stale": {"activate": True}},
        }
        first = model.normalize_config(raw)
        second = model.normalize_config(raw)

        self.assertEqual(first["controlled_entities"], ["light.a", "switch.b"])
        self.assertEqual(first["behavior"]["off_delay"], 30)
        self.assertEqual(first["behavior"]["activation_delay"], 0)
        self.assertNotIn("light.stale", first["device_settings"])
        first["activation"]["motion_entities"].append("binary_sensor.motion")
        self.assertEqual(second["activation"]["motion_entities"], [])

    def test_profile_target_overrides_base_target(self) -> None:
        config = model.normalize_config(
            {
                "controlled_entities": ["light.lamp"],
                "device_settings": {
                    "light.lamp": {"target": {"state": "on", "brightness_pct": 80}}
                },
                "profiles": {
                    "default": {
                        "activation_targets": {},
                        "off_targets": {},
                    },
                    "night": {
                        "activation_targets": {
                            "light.lamp": {"state": "on", "brightness_pct": 12}
                        },
                        "off_targets": {},
                    },
                },
            }
        )
        self.assertEqual(
            model.target_for_entity(config, "night", "light.lamp", turning_off=False)[
                "brightness_pct"
            ],
            12,
        )

    def test_numeric_activation_target_references_are_normalized(self) -> None:
        config = model.normalize_config(
            {
                "controlled_entities": ["light.lamp"],
                "device_settings": {
                    "light.lamp": {
                        "target": {
                            "state": "on",
                            "brightness_pct": 50,
                            "brightness_pct_entity": " sensor.level ",
                            "color_temp_kelvin_entity": "   ",
                        }
                    }
                },
                "profiles": {
                    "night": {
                        "activation_targets": {
                            "light.lamp": {
                                "state": "on",
                                "color_temp_kelvin": 2700,
                                "color_temp_kelvin_entity": "number.kelvin",
                            }
                        }
                    }
                },
            }
        )

        base = config["device_settings"]["light.lamp"]["target"]
        assert base["brightness_pct_entity"] == "sensor.level"
        assert "color_temp_kelvin_entity" not in base
        assert (
            config["profiles"]["night"]["activation_targets"]["light.lamp"][
                "color_temp_kelvin_entity"
            ]
            == "number.kelvin"
        )


class TargetTests(unittest.TestCase):
    """Captured state, matching, and interpolation tests."""

    def test_capture_light_complete_target(self) -> None:
        state = FakeState(
            "light.lamp",
            "on",
            {
                "brightness": 128,
                "color_mode": "color_temp",
                "rgb_color": (10, 20, 30),
                "color_temp_kelvin": 3000,
                "effect": "candle",
            },
        )
        captured = model.capture_target(state)
        self.assertEqual(captured["state"], "on")
        self.assertAlmostEqual(captured["brightness_pct"], 50.2)
        self.assertEqual(captured["color_temp_kelvin"], 3000)
        self.assertNotIn("rgb_color", captured)
        self.assertEqual(captured["effect"], "candle")

    def test_capture_cover_and_default_off(self) -> None:
        state = FakeState("cover.blind", "open", {"current_position": 42})
        self.assertEqual(
            model.capture_target(state), {"state": "position", "position": 42}
        )
        self.assertEqual(model.default_off_target("cover.blind"), {"state": "closed"})

    def test_all_set_matching_uses_tolerances(self) -> None:
        state = FakeState(
            "light.lamp",
            "on",
            {
                "brightness": 127,
                "rgb_color": (101, 99, 102),
                "color_temp_kelvin": 3010,
            },
        )
        target = {
            "state": "on",
            "brightness_pct": 50,
            "rgb_color": [100, 100, 100],
            "color_temp_kelvin": 3000,
        }
        self.assertTrue(model.states_match_target(state, target))
        target["brightness_pct"] = 60
        self.assertFalse(model.states_match_target(state, target))

    def test_interpolate_target_and_final_off(self) -> None:
        start = {"state": "on", "brightness_pct": 100, "rgb_color": [0, 0, 0]}
        target = {"state": "off", "brightness_pct": 0, "rgb_color": [100, 50, 0]}
        halfway = model.interpolate_target(start, target, 0.5)
        self.assertEqual(halfway["state"], "on")
        self.assertEqual(halfway["brightness_pct"], 50)
        self.assertEqual(halfway["rgb_color"], [50, 25, 0])
        self.assertEqual(model.interpolate_target(start, target, 1)["state"], "off")


class ProfileTests(unittest.TestCase):
    """Mode and cross-midnight time-period selection tests."""

    def test_mode_profile_mapping(self) -> None:
        config = model.normalize_config(
            {
                "profile_strategy": "mode",
                "mode_profiles": {"Night": "night"},
                "profiles": {
                    "night": {
                        "activation_targets": {},
                        "off_targets": {},
                    }
                },
            }
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 19, 12), "Night"),
            "night",
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 19, 12), "Away"),
            model.PROFILE_MODE_INACTIVE,
        )

    def test_periods_are_start_points_and_wrap_midnight(self) -> None:
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "periods": [
                    {
                        "name": "Evening",
                        "start": "22:00:00",
                        "weekdays": ["mon"],
                        "profile": "evening",
                    },
                    {
                        "name": "Day",
                        "start": "06:00:00",
                        "weekdays": ["tue"],
                        "profile": "day",
                    },
                ],
            }
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 21, 1, 0), None),
            "evening",
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 21, 8, 0), None),
            "day",
        )

    def test_legacy_inline_period_weekdays_are_migrated_without_behavior_change(
        self,
    ) -> None:
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "periods": [
                    {
                        "name": "Legacy weekend",
                        "start": "09:00:00",
                        "weekdays": ["sat", "sun"],
                        "profile": "weekend",
                    }
                ],
            }
        )

        self.assertEqual(config["periods"][0]["day_group_ids"], [])
        self.assertEqual(config["periods"][0]["start_event"], "time")
        self.assertEqual(config["periods"][0]["start_offset_seconds"], 0.0)
        self.assertEqual(
            model.effective_period_weekdays(config, config["periods"][0]),
            ("sat", "sun"),
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 19, 10, 0)),
            "weekend",
        )

    def test_named_day_groups_are_reusable_across_multiple_period_windows(
        self,
    ) -> None:
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "day_groups": {
                    "workdays": {
                        "name": "Workdays",
                        "weekdays": ["mon", "tue", "wed", "thu", "fri"],
                    },
                    "weekend": {
                        "name": "Weekend",
                        "weekdays": ["sat", "sun"],
                    },
                },
                "periods": [
                    {
                        "name": "Morning",
                        "start": "06:00:00",
                        "day_group_ids": ["workdays", "weekend"],
                        "weekdays": [],
                        "profile": "morning",
                    },
                    {
                        "name": "Evening",
                        "start": "18:00:00",
                        "day_group_ids": ["workdays", "weekend"],
                        "weekdays": [],
                        "profile": "evening",
                    },
                ],
            }
        )

        self.assertEqual(
            model.effective_period_weekdays(config, config["periods"][0]),
            ("mon", "tue", "wed", "thu", "fri", "sat", "sun"),
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 19, 7, 0)),
            "morning",
        )
        self.assertEqual(
            model.resolve_profile(config, datetime(2026, 7, 19, 19, 0)),
            "evening",
        )

    def test_named_and_inline_period_days_are_additive(self) -> None:
        config = model.normalize_config(
            {
                "day_groups": {
                    "weekend": {"name": "Weekend", "weekdays": ["sat", "sun"]}
                },
                "periods": [
                    {
                        "start": "08:00:00",
                        "day_group_ids": ["weekend"],
                        "weekdays": ["fri"],
                        "profile": "late_week",
                    }
                ],
            }
        )

        self.assertEqual(
            model.effective_period_weekdays(config, config["periods"][0]),
            ("sat", "sun", "fri"),
        )

    def test_invalid_explicit_legacy_weekday_does_not_expand_to_every_day(
        self,
    ) -> None:
        config = model.normalize_config(
            {"periods": [{"start": "08:00:00", "weekdays": ["funday"]}]}
        )

        self.assertEqual(
            model.effective_period_weekdays(config, config["periods"][0]), ()
        )

    def test_solar_periods_use_real_event_dates_and_signed_offsets(self) -> None:
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "periods": [
                    {
                        "start": "06:00:00",
                        "start_event": "sunrise",
                        "start_offset_seconds": 1800,
                        "weekdays": ["mon"],
                        "profile": "morning",
                    },
                    {
                        "start": "18:00:00",
                        "start_event": "sunset",
                        "start_offset_seconds": -1800,
                        "weekdays": ["mon"],
                        "profile": "evening",
                    },
                ],
            }
        )

        def solar(day: date, event: str) -> datetime:
            hour = 6 if event == "sunrise" else 18
            return datetime.combine(day, time(hour), UTC)

        assert (
            model.resolve_profile(
                config, datetime(2026, 7, 20, 6, 31, tzinfo=UTC), None, solar
            )
            == "morning"
        )
        assert (
            model.resolve_profile(
                config, datetime(2026, 7, 20, 17, 31, tzinfo=UTC), None, solar
            )
            == "evening"
        )

    def test_negative_offset_can_start_tomorrows_period_today(self) -> None:
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "periods": [
                    {
                        "start": "00:30:00",
                        "start_event": "time",
                        "start_offset_seconds": -3600,
                        "weekdays": ["mon"],
                        "profile": "early",
                    }
                ],
            }
        )

        assert model.resolve_profile(config, datetime(2026, 7, 19, 23, 45)) == "early"

    def test_dst_nonexistent_fixed_boundary_is_skipped(self) -> None:
        eastern = ZoneInfo("America/New_York")
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "periods": [
                    {
                        "start": "00:00:00",
                        "weekdays": ["sun"],
                        "profile": "baseline",
                    },
                    {
                        "start": "02:30:00",
                        "weekdays": ["sun"],
                        "profile": "nonexistent",
                    },
                ],
            }
        )

        assert (
            model.resolve_profile(config, datetime(2026, 3, 8, 3, 30, tzinfo=eastern))
            == "baseline"
        )

    def test_dst_repeated_fixed_boundaries_are_ordered_by_fold(self) -> None:
        eastern = ZoneInfo("America/New_York")
        config = model.normalize_config(
            {
                "profile_strategy": "period",
                "periods": [
                    {
                        "start": "01:30:00",
                        "weekdays": ["sun"],
                        "profile": "half_past",
                    },
                    {
                        "start": "01:45:00",
                        "weekdays": ["sun"],
                        "profile": "quarter_to",
                    },
                ],
            }
        )

        assert (
            model.resolve_profile(
                config,
                datetime(2026, 11, 1, 1, 50, tzinfo=eastern, fold=0),
            )
            == "quarter_to"
        )
        assert (
            model.resolve_profile(
                config,
                datetime(2026, 11, 1, 1, 35, tzinfo=eastern, fold=1),
            )
            == "half_past"
        )


class RuntimeFlagTests(unittest.TestCase):
    """Orthogonal logical-state latch tests."""

    def test_pause_blocks_automatic_activation_and_turn_off(self) -> None:
        flags = model.RuntimeFlags(paused=True)
        self.assertFalse(flags.activation_allowed())
        self.assertFalse(flags.off_allowed())
        self.assertTrue(flags.off_allowed(force=True))

    def test_activation_and_off_latches_are_independent(self) -> None:
        flags = model.RuntimeFlags(activation_disabled=True, off_disabled=False)
        self.assertFalse(flags.activation_allowed())
        self.assertTrue(flags.off_allowed())
        flags.activation_disabled = False
        flags.off_disabled = True
        self.assertTrue(flags.activation_allowed())
        self.assertFalse(flags.off_allowed())

    def test_force_bypasses_runtime_latches(self) -> None:
        flags = model.RuntimeFlags(
            paused=True,
            activation_disabled=True,
            off_disabled=True,
            manual_off_latched=True,
        )
        self.assertTrue(flags.activation_allowed(force=True))
        self.assertTrue(flags.off_allowed(force=True))


class AdditionalParityModelTests(unittest.TestCase):
    """Pure-model prerequisites for the documented parity matrix.

    These tests intentionally do not claim live Hubitat parity. They protect
    deterministic helpers that controller and golden-master tests rely on.
    """

    def test_runtime_flags_round_trip_and_ignore_unknown_fields(self) -> None:
        restored = model.RuntimeFlags.from_dict(
            {
                "paused": True,
                "activated": True,
                "manual_off_latched": True,
                "active_profile": "night",
                "future_field": "ignored",
            }
        )

        self.assertTrue(restored.paused)
        self.assertTrue(restored.activated)
        self.assertTrue(restored.manual_off_latched)
        self.assertEqual(restored.active_profile, "night")
        self.assertNotIn("future_field", restored.as_dict())
        self.assertEqual(
            model.RuntimeFlags.from_dict(restored.as_dict()).as_dict(),
            restored.as_dict(),
        )

    def test_profile_off_target_overrides_default_and_device_target(self) -> None:
        config = model.normalize_config(
            {
                "controlled_entities": ["light.lamp"],
                "device_settings": {
                    "light.lamp": {"off_target": {"state": "on", "brightness_pct": 20}}
                },
                "profiles": {
                    "default": {
                        "activation_targets": {},
                        "off_targets": {"light.lamp": {"state": "off"}},
                    },
                    "night": {
                        "activation_targets": {},
                        "off_targets": {
                            "light.lamp": {"state": "on", "brightness_pct": 3}
                        },
                    },
                },
            }
        )

        self.assertEqual(
            model.target_for_entity(config, "night", "light.lamp", turning_off=True),
            {"state": "on", "brightness_pct": 3},
        )
        self.assertEqual(
            model.target_for_entity(config, "missing", "light.lamp", turning_off=True),
            {"state": "off"},
        )

    def test_unknown_and_unavailable_states_never_match_targets(self) -> None:
        unavailable_states = (
            None,
            FakeState("light.lamp", "unknown"),
            FakeState("light.lamp", "unavailable"),
        )
        for unavailable in unavailable_states:
            with self.subTest(state=unavailable):
                self.assertFalse(
                    model.states_match_target(unavailable, {"state": "off"})
                )
                self.assertFalse(
                    model.states_match_target(unavailable, {"state": "ignore"})
                )

    def test_capture_fan_button_and_switch_targets(self) -> None:
        self.assertEqual(
            model.capture_target(FakeState("fan.ceiling", "on", {"percentage": 37})),
            {"state": "on", "percentage": 37},
        )
        self.assertEqual(
            model.capture_target(FakeState("button.scene", "2026-07-19T12:00:00")),
            {"state": "press"},
        )
        self.assertEqual(
            model.capture_target(FakeState("switch.plug", "off")),
            {"state": "off"},
        )

    def test_cover_position_activity_and_matching_tolerance(self) -> None:
        almost_half = FakeState("cover.blind", "open", {"current_position": 49})
        outside_tolerance = FakeState("cover.blind", "open", {"current_position": 48})

        self.assertTrue(model.is_on_state(almost_half))
        self.assertTrue(
            model.states_match_target(
                almost_half, {"state": "position", "position": 50}
            )
        )
        self.assertFalse(
            model.states_match_target(
                outside_tolerance, {"state": "position", "position": 50}
            )
        )

    def test_interpolation_clamps_ratio_and_handles_other_numeric_targets(self) -> None:
        start = {"state": "on", "percentage": 20, "position": 10}
        target = {"state": "on", "percentage": 80, "position": 90}

        self.assertEqual(model.interpolate_target(start, target, -1)["percentage"], 20)
        halfway = model.interpolate_target(start, target, 0.5)
        self.assertEqual(halfway["percentage"], 50)
        self.assertEqual(halfway["position"], 50)
        self.assertEqual(model.interpolate_target(start, target, 2)["position"], 90)

    def test_matching_checks_every_forwarded_light_attribute(self) -> None:
        state = FakeState(
            "light.lamp",
            "on",
            {
                "brightness": 128,
                "hs_color": [120, 50],
                "xy_color": [0.3, 0.4],
                "effect": "rainbow",
            },
        )
        target = {
            "state": "on",
            "hs_color": [120, 50],
            "xy_color": [0.3, 0.4],
            "effect": "rainbow",
        }

        self.assertTrue(model.states_match_target(state, target))
        for key, value in (
            ("hs_color", [140, 50]),
            ("xy_color", [0.32, 0.4]),
            ("effect", "solid"),
        ):
            with self.subTest(key=key):
                changed = dict(target)
                changed[key] = value
                self.assertFalse(model.states_match_target(state, changed))


if __name__ == "__main__":
    unittest.main()
