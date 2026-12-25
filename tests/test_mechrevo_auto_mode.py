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


class AutoModeTests(unittest.TestCase):
    def test_ac_ramp_up_and_cool_down_with_hysteresis(self):
        ctrl = mod.AutoModeController()
        # Idle stays on office
        self.assertEqual(ctrl.choose_target("mechrevo_office", True, 5.0, 0), "mechrevo_office")
        # Single medium spike does not flip immediately
        self.assertEqual(ctrl.choose_target("mechrevo_office", True, 35.0, 0), "mechrevo_office")
        # Second consecutive medium spike ramps to gaming
        self.assertEqual(ctrl.choose_target("mechrevo_office", True, 40.0, 0), "mechrevo_gaming")
        # Three consecutive high spikes ramp to turbo
        ctrl.choose_target("mechrevo_gaming", True, 70.0, 0)
        ctrl.choose_target("mechrevo_gaming", True, 72.0, 0)
        self.assertEqual(ctrl.choose_target("mechrevo_gaming", True, 75.0, 0), "mechrevo_turbo")
        # Dropping below 45% CPU and 50% GPU steps down to gaming
        self.assertEqual(ctrl.choose_target("mechrevo_turbo", True, 25.0, 0), "mechrevo_gaming")
        # Sustained idle (8 ticks) returns to office
        res = "mechrevo_gaming"
        for _ in range(7):
            res = ctrl.choose_target("mechrevo_gaming", True, 5.0, 0)
            self.assertEqual(res, "mechrevo_gaming")
        self.assertEqual(ctrl.choose_target("mechrevo_gaming", True, 5.0, 0), "mechrevo_office")

    def test_battery_mode_switches_between_battery_and_office(self):
        ctrl = mod.AutoModeController()
        self.assertEqual(ctrl.choose_target("mechrevo_gaming", False, 10.0, 0), "mechrevo_battery")
        ctrl.choose_target("mechrevo_battery", False, 60.0, 0)
        ctrl.choose_target("mechrevo_battery", False, 60.0, 0)
        self.assertEqual(ctrl.choose_target("mechrevo_battery", False, 60.0, 0), "mechrevo_office")
        for _ in range(7):
            self.assertEqual(ctrl.choose_target("mechrevo_office", False, 10.0, 0), "mechrevo_office")
        self.assertEqual(ctrl.choose_target("mechrevo_office", False, 10.0, 0), "mechrevo_battery")

    def test_sleeping_dgpu_never_invokes_nvidia_smi(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_file = Path(tmp) / "runtime_status"
            status_file.write_text("suspended\n", encoding="utf-8")
            with mock.patch.object(mod, "DGPU_RUNTIME_STATUS_PATH", status_file), \
                 mock.patch.object(mod.subprocess, "check_output") as mock_cmd:
                self.assertEqual(mod._read_dgpu_util(), 0)
                mock_cmd.assert_not_called()

    def test_state_persistence_and_set_mode_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "auto_mode.json"
            with mock.patch.object(mod, "get_state_file", return_value=state_file), \
                 mock.patch.object(mod, "sync_oem_profiles", return_value=False), \
                 mock.patch.object(mod, "_is_ac_online", return_value=True), \
                 mock.patch.object(mod, "_apply_profile_id") as mock_apply:
                mod.set_mode("auto")
                self.assertTrue(mod.is_auto_mode_enabled())
                mock_apply.assert_called_with("mechrevo_office")
                data = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(data, {"enabled": True})

                # Switching to a fixed profile disables auto mode
                mod.set_mode("turbo")
                self.assertFalse(mod.is_auto_mode_enabled())
                mock_apply.assert_called_with("mechrevo_turbo")

    def test_tick_noop_when_auto_disabled(self):
        ctrl = mod.AutoModeController()
        with mock.patch.object(mod, "is_auto_mode_enabled", return_value=False), \
             mock.patch.object(mod, "_apply_profile_id") as mock_apply:
            self.assertIsNone(ctrl.tick(current_id="mechrevo_office", now=10.0))
            mock_apply.assert_not_called()

    def test_tick_switches_when_auto_enabled_and_load_arrives(self):
        ctrl = mod.AutoModeController(poll_interval=1.0)
        cpu_seq = iter([(900, 1000), (950, 1100), (1000, 1200)])
        with mock.patch.object(mod, "is_auto_mode_enabled", return_value=True), \
             mock.patch.object(mod, "_read_cpu_times", side_effect=lambda: next(cpu_seq)), \
             mock.patch.object(mod, "_is_ac_online", return_value=True), \
             mock.patch.object(mod, "_apply_profile_id") as mock_apply:
            self.assertIsNone(ctrl.tick(current_id="mechrevo_office", now=1.0))
            self.assertIsNone(ctrl.tick(current_id="mechrevo_office", now=2.0))
            self.assertEqual(ctrl.tick(current_id="mechrevo_office", now=3.0), "mechrevo_gaming")
            mock_apply.assert_called_once_with("mechrevo_gaming")


if __name__ == "__main__":
    unittest.main()
