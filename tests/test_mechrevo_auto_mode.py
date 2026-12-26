import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mechrevo_control.py"
spec = importlib.util.spec_from_file_location("mechrevo_control_auto_test", SCRIPT)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)


def run_steps(ctrl, current, ac, cpu, gpu, temp, count, start_t, dt=2.0):
    t = start_t
    transitions = []
    for _ in range(count):
        nxt = ctrl.choose_target(current, ac, cpu, gpu, temp_c=temp, now=t)
        if nxt and nxt != current:
            ctrl.record_transition(current, nxt, t)
            transitions.append((t, current, nxt))
            current = nxt
        t += dt
    return current, transitions, t


class AutoModeTests(unittest.TestCase):
    def test_short_cpu_spikes_never_trigger_abrupt_fan_ramp(self):
        ctrl = mod.AutoModeController(use_quiet_step=True)
        # Establish calm baseline
        cur, tr, t = run_steps(ctrl, "mechrevo_office", True, 6.0, 0, 48.0, 5, 0.0)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual(tr, [])
        # Sudden 6-second 95% burst (3 ticks) then back to idle
        cur, tr, t = run_steps(ctrl, cur, True, 95.0, 0, 62.0, 3, t)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual(tr, [])
        cur, tr, t = run_steps(ctrl, cur, True, 8.0, 0, 50.0, 6, t)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual(tr, [])

    def test_ac_strictly_single_step_upgrade_respects_dwell_and_quiet_buffer(self):
        ctrl = mod.AutoModeController(use_quiet_step=True)
        cur, _, t = run_steps(ctrl, "mechrevo_office", True, 5.0, 0, 48.0, 3, 0.0)
        # Sustained 90% load at moderate temp (72C, below emergency)
        cur, tr, t = run_steps(ctrl, cur, True, 90.0, 0, 72.0, 50, t)
        self.assertEqual(cur, "mechrevo_turbo")
        self.assertEqual(
            [(a, b) for _, a, b in tr],
            [
                ("mechrevo_office", "mechrevo_gaming_quiet"),
                ("mechrevo_gaming_quiet", "mechrevo_gaming"),
                ("mechrevo_gaming", "mechrevo_turbo"),
            ],
        )
        # Every consecutive upgrade must respect MIN_DWELL_BETWEEN_UPGRADES (24s)
        for i in range(1, len(tr)):
            self.assertGreaterEqual(tr[i][0] - tr[i - 1][0], ctrl.MIN_DWELL_BETWEEN_UPGRADES)

    def test_downgrade_blocked_by_dwell_and_residual_heat_and_never_skips_tiers(self):
        ctrl = mod.AutoModeController(use_quiet_step=True)
        # Start in turbo just after an upgrade at t=100
        ctrl.record_transition("mechrevo_gaming", "mechrevo_turbo", 100.0)
        # Immediate idle drop for 40s (20 ticks) must NOT step down before 45s dwell
        cur, tr, t = run_steps(ctrl, "mechrevo_turbo", True, 2.0, 0, 60.0, 20, 102.0)
        self.assertEqual(cur, "mechrevo_turbo")
        self.assertEqual(tr, [])
        # Even past dwell, high residual temperature (78C >= 74C) holds turbo until cool
        cur, tr, t = run_steps(ctrl, cur, True, 2.0, 0, 78.0, 15, t)
        self.assertEqual(cur, "mechrevo_turbo")
        self.assertEqual(tr, [])
        # Once temperature cools down to 50C, step down smoothly one tier at a time
        cur, tr, t = run_steps(ctrl, cur, True, 2.0, 0, 50.0, 120, t)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual(
            [(a, b) for _, a, b in tr],
            [
                ("mechrevo_turbo", "mechrevo_gaming"),
                ("mechrevo_gaming", "mechrevo_gaming_quiet"),
                ("mechrevo_gaming_quiet", "mechrevo_office"),
            ],
        )
        for i in range(1, len(tr)):
            self.assertGreaterEqual(tr[i][0] - tr[i - 1][0], ctrl.MIN_DWELL_BEFORE_DOWNGRADE)

    def test_emergency_temperature_bypasses_upgrade_cooldown_single_step(self):
        ctrl = mod.AutoModeController(use_quiet_step=True)
        # Just downgraded at t=100 (normally 20s upgrade cooldown)
        ctrl.record_transition("mechrevo_gaming_quiet", "mechrevo_office", 100.0)
        # Sudden 90C thermal spike sustained for 3 ticks (6s) overrides cooldown by 1 step only
        cur, tr, _ = run_steps(ctrl, "mechrevo_office", True, 20.0, 0, 90.0, 3, 102.0)
        self.assertEqual(cur, "mechrevo_gaming_quiet")
        self.assertEqual(len(tr), 1)

    def test_three_tier_fallback_when_gaming_quiet_unavailable(self):
        ctrl = mod.AutoModeController(use_quiet_step=False)
        cur, _, t = run_steps(ctrl, "mechrevo_office", True, 5.0, 0, 48.0, 3, 0.0)
        cur, tr_up, t = run_steps(ctrl, cur, True, 90.0, 0, 72.0, 40, t)
        self.assertEqual(
            [(a, b) for _, a, b in tr_up],
            [
                ("mechrevo_office", "mechrevo_gaming"),
                ("mechrevo_gaming", "mechrevo_turbo"),
            ],
        )
        cur, tr_dn, _ = run_steps(ctrl, cur, True, 2.0, 0, 48.0, 90, t)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual(
            [(a, b) for _, a, b in tr_dn],
            [
                ("mechrevo_turbo", "mechrevo_gaming"),
                ("mechrevo_gaming", "mechrevo_office"),
            ],
        )

    def test_battery_unplug_steps_down_smoothly_instead_of_abrupt_drop(self):
        ctrl = mod.AutoModeController(use_quiet_step=True)
        # Unplug while on turbo: must walk down one step per BATTERY_STEP_DOWN_DWELL
        cur, tr, t = run_steps(ctrl, "mechrevo_turbo", False, 10.0, 0, 52.0, 20, 0.0)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual(
            [(a, b) for _, a, b in tr],
            [
                ("mechrevo_turbo", "mechrevo_gaming"),
                ("mechrevo_gaming", "mechrevo_gaming_quiet"),
                ("mechrevo_gaming_quiet", "mechrevo_office"),
            ],
        )
        for i in range(1, len(tr)):
            self.assertGreaterEqual(tr[i][0] - tr[i - 1][0], ctrl.BATTERY_STEP_DOWN_DWELL)
        # Sustained idle on battery then settles into mechrevo_battery after dwell
        cur, tr2, t = run_steps(ctrl, cur, False, 5.0, 0, 48.0, 40, t)
        self.assertEqual(cur, "mechrevo_battery")
        self.assertEqual([(a, b) for _, a, b in tr2], [("mechrevo_office", "mechrevo_battery")])
        # Sustained heavy load on battery steps up to office after cooldown
        cur, tr3, _ = run_steps(ctrl, cur, False, 80.0, 0, 68.0, 25, t)
        self.assertEqual(cur, "mechrevo_office")
        self.assertEqual([(a, b) for _, a, b in tr3], [("mechrevo_battery", "mechrevo_office")])

    def test_fan_boost_is_not_overridden(self):
        ctrl = mod.AutoModeController(use_quiet_step=True)
        cur, tr, _ = run_steps(ctrl, "mechrevo_fan_boost", True, 2.0, 0, 45.0, 30, 0.0)
        self.assertEqual(cur, "mechrevo_fan_boost")
        self.assertEqual(tr, [])

    def test_thermal_sensor_reader_prefers_mechrevo_ec_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hwmon = root / "hwmon"
            dev = hwmon / "hwmon9"
            dev.mkdir(parents=True)
            (dev / "name").write_text("mechrevo_ec\n", encoding="utf-8")
            (dev / "temp1_input").write_text("54000\n", encoding="utf-8")
            (dev / "temp2_input").write_text("42000\n", encoding="utf-8")
            tz = root / "thermal"
            tz.mkdir()
            with mock.patch.object(mod, "HWMON_ROOT", hwmon), \
                 mock.patch.object(mod, "THERMAL_ZONE_ROOT", tz):
                self.assertEqual(mod._read_thermal_celsius(), 54.0)

            # Fallback to x86_pkg_temp when mechrevo_ec is absent
            (dev / "name").write_text("other\n", encoding="utf-8")
            z2 = tz / "thermal_zone2"
            z2.mkdir()
            (z2 / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
            (z2 / "temp").write_text("61000\n", encoding="utf-8")
            with mock.patch.object(mod, "HWMON_ROOT", hwmon), \
                 mock.patch.object(mod, "THERMAL_ZONE_ROOT", tz):
                self.assertEqual(mod._read_thermal_celsius(), 61.0)

            # Reject bogus/unreadable values gracefully
            (z2 / "temp").write_text("999000\n", encoding="utf-8")
            with mock.patch.object(mod, "HWMON_ROOT", hwmon), \
                 mock.patch.object(mod, "THERMAL_ZONE_ROOT", tz):
                self.assertIsNone(mod._read_thermal_celsius())

    def test_sleeping_dgpu_never_invokes_nvidia_smi(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_file = Path(tmp) / "runtime_status"
            status_file.write_text("suspended\n", encoding="utf-8")
            with mock.patch.object(mod, "DGPU_RUNTIME_STATUS_PATH", status_file), \
                 mock.patch.object(mod.subprocess, "check_output") as mock_cmd:
                self.assertEqual(mod._read_dgpu_util(), 0)
                mock_cmd.assert_not_called()

    def test_state_persistence_and_smooth_set_mode_auto_handover(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "auto_mode.json"
            with mock.patch.object(mod, "get_state_file", return_value=state_file), \
                 mock.patch.object(mod, "sync_oem_profiles", return_value=False), \
                 mock.patch.object(mod, "_is_ac_online", return_value=True), \
                 mock.patch.object(mod, "get_current_mode_info", return_value=("Gaming", "mechrevo_gaming")), \
                 mock.patch.object(mod, "_apply_profile_id") as mock_apply:
                # Enabling auto while already on a valid AC profile keeps it (no abrupt drop)
                mod.set_mode("auto")
                self.assertTrue(mod.is_auto_mode_enabled())
                mock_apply.assert_not_called()
                data = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(data, {"enabled": True})

                # Switching to a fixed profile disables auto mode
                mod.set_mode("turbo")
                self.assertFalse(mod.is_auto_mode_enabled())
                mock_apply.assert_called_with("mechrevo_turbo")

            # Enabling auto from fan_boost on AC safely moves to office
            with mock.patch.object(mod, "get_state_file", return_value=state_file), \
                 mock.patch.object(mod, "sync_oem_profiles", return_value=False), \
                 mock.patch.object(mod, "_is_ac_online", return_value=True), \
                 mock.patch.object(mod, "get_current_mode_info", return_value=("Boost", "mechrevo_fan_boost")), \
                 mock.patch.object(mod, "_apply_profile_id") as mock_apply:
                mod.set_mode("auto")
                mock_apply.assert_called_once_with("mechrevo_office")

    def test_tick_noop_when_auto_disabled_and_recovers_after_apply_error(self):
        ctrl = mod.AutoModeController(poll_interval=1.0)
        with mock.patch.object(mod, "is_auto_mode_enabled", return_value=False), \
             mock.patch.object(mod, "_apply_profile_id") as mock_apply:
            self.assertIsNone(ctrl.tick(current_id="mechrevo_office", now=10.0))
            mock_apply.assert_not_called()

        # Sustained 80% CPU for 6 ticks; first apply raises, retry succeeds
        cpu_seq = iter([(i * 20, i * 100) for i in range(1, 10)])
        apply_side_effects = [RuntimeError("dbus busy"), None]
        with mock.patch.object(mod, "is_auto_mode_enabled", return_value=True), \
             mock.patch.object(mod, "_read_available_profile_ids", return_value={"mechrevo_office", "mechrevo_gaming_quiet", "mechrevo_gaming", "mechrevo_turbo"}), \
             mock.patch.object(mod, "_read_cpu_times", side_effect=lambda: next(cpu_seq)), \
             mock.patch.object(mod, "_is_ac_online", return_value=True), \
             mock.patch.object(mod, "_read_thermal_celsius", return_value=62.0), \
             mock.patch.object(mod, "_apply_profile_id", side_effect=apply_side_effects) as mock_apply:
            # First tick seeds _prev_cpu; next 4 ticks accumulate up_cnt=1..4
            for t in (11.0, 12.0, 13.0, 14.0, 15.0):
                self.assertIsNone(ctrl.tick(current_id="mechrevo_office", now=t))
            # Tick 6 attempts switch and fails -> must NOT record transition
            with self.assertRaises(RuntimeError):
                ctrl.tick(current_id="mechrevo_office", now=16.0)
            self.assertIsNone(ctrl._last_switch_at)
            # Tick 7 retries and succeeds -> transitions to mechrevo_gaming_quiet
            self.assertEqual(ctrl.tick(current_id="mechrevo_office", now=17.0), "mechrevo_gaming_quiet")
            self.assertEqual(ctrl._last_switch_at, 17.0)
            self.assertEqual(mock_apply.call_count, 2)


if __name__ == "__main__":
    unittest.main()
