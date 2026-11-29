"""Regression tests for the physical performance-mode cycle."""
import importlib.util
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import select
import struct
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts" / "mechrevo_control.py"


def load_control_module():
    spec = importlib.util.spec_from_file_location("mechrevo_control_under_test", SOURCE)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Unable to load {SOURCE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


control = load_control_module()


class PerformanceModeCycleTests(unittest.TestCase):
    def call_with_profile(self, profile_id):
        with mock.patch.object(control, "get_current_mode_info", return_value=("", profile_id)), \
                mock.patch.object(control, "set_mode") as set_mode:
            result = control.cycle_mode(notify=False)
        return result, set_mode

    def test_office_advances_to_gaming(self):
        result, set_mode = self.call_with_profile("mechrevo_office")
        self.assertEqual(result, "gaming")
        set_mode.assert_called_once_with("gaming", notify=False)

    def test_gaming_advances_to_turbo(self):
        result, set_mode = self.call_with_profile("mechrevo_gaming")
        self.assertEqual(result, "turbo")
        set_mode.assert_called_once_with("turbo", notify=False)

    def test_gaming_quiet_advances_to_turbo(self):
        result, set_mode = self.call_with_profile("mechrevo_gaming_quiet")
        self.assertEqual(result, "turbo")
        set_mode.assert_called_once_with("turbo", notify=False)

    def test_turbo_wraps_back_to_office(self):
        result, set_mode = self.call_with_profile("mechrevo_turbo")
        self.assertEqual(result, "office")
        set_mode.assert_called_once_with("office", notify=False)

    def test_software_variants_advance_from_their_hardware_step(self):
        for profile, expected in (("__default_custom_profile__", "turbo"),
                                  ("mechrevo_fan_boost", "office")):
            with self.subTest(profile=profile):
                result, set_mode = self.call_with_profile(profile)
                self.assertEqual(result, expected)
                set_mode.assert_called_once_with(expected, notify=False)

    def test_unknown_profile_falls_back_to_gaming(self):
        result, set_mode = self.call_with_profile("some-user-profile")
        self.assertEqual(result, "gaming")
        set_mode.assert_called_once_with("gaming", notify=False)


class HardwareCycleBoundaryTests(unittest.TestCase):
    """Exercise the real cycle and switch functions at their DBus/ioctl edges."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.active_id = "mechrevo_office"
        self.raw_mode = 0xa0
        self.writes = []
        self.requests = []
        stack.enter_context(mock.patch.object(control, "sync_oem_profiles"))
        self.bus = stack.enter_context(mock.patch.object(control, "call_tccd_dbus", side_effect=self.dbus))
        stack.enter_context(mock.patch.object(Path, "exists", return_value=True))
        stack.enter_context(mock.patch.object(control.os, "open", return_value=7))
        self.close = stack.enter_context(mock.patch.object(control.os, "close"))
        self.ioctl = stack.enter_context(mock.patch.object(control.fcntl, "ioctl", side_effect=self.mode_ioctl))
        self.notify = stack.enter_context(mock.patch.object(control, "send_notification"))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))

    def dbus(self, method, *arguments):
        if method == "GetActiveProfileJSON":
            profile = {"id": self.active_id, "name": self.active_id}
            return json.dumps({"type": "s", "data": [json.dumps(profile)]})
        self.assertEqual(method, "SetTempProfileById")
        self.assertEqual(arguments[0], "s")
        self.active_id = arguments[1]
        self.requests.append(self.active_id)
        return '{"type":"b","data":[true]}'

    def mode_ioctl(self, fd, command, argument, *_):
        self.assertEqual(fd, 7)
        if command == 0x4008F012:
            self.raw_mode = struct.unpack("i", argument)[0]
            self.writes.append(self.raw_mode)
        else:
            self.assertEqual(command, 0x8008EF14)
            argument[:4] = struct.pack("i", self.raw_mode)
        return 0

    def test_complete_cycle_requests_three_distinct_hardware_modes(self):
        result = [control.cycle_mode(notify=True) for _ in range(3)]
        self.assertEqual(result, ["gaming", "turbo", "office"])
        self.assertEqual(self.requests, ["mechrevo_gaming", "mechrevo_turbo", "mechrevo_office"])
        self.assertEqual(self.writes, [0x00, 0x10, 0xa0])
        self.assertEqual(self.active_id, "mechrevo_office")
        self.assertEqual(self.notify.call_count, 3)
        self.assertEqual(self.close.call_count, 3)

    def test_variants_do_not_repeat_the_same_hardware_mode(self):
        for profile, expected_id, raw in (("mechrevo_gaming_quiet", "mechrevo_turbo", 0x10),
                                          ("__default_custom_profile__", "mechrevo_turbo", 0x10),
                                          ("mechrevo_fan_boost", "mechrevo_office", 0xa0)):
            with self.subTest(profile=profile):
                self.active_id = profile
                control.cycle_mode(notify=False)
                self.assertEqual(self.active_id, expected_id)
                self.assertEqual(self.writes[-1], raw)
        self.notify.assert_not_called()

    def test_profile_read_failure_does_not_select_a_fallback_or_announce_success(self):
        self.bus.side_effect = OSError("profile read disconnected")
        with self.assertRaisesRegex(OSError, "profile read disconnected"):
            control.cycle_mode(notify=True)
        self.assertEqual(self.requests, [])
        self.ioctl.assert_not_called()
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())

    def test_rejected_switch_does_not_write_hardware_or_announce_success(self):
        def reject(method, *arguments):
            if method == "SetTempProfileById":
                return '{"type":"b","data":[false]}'
            return self.dbus(method, *arguments)
        self.bus.side_effect = reject
        with self.assertRaisesRegex(RuntimeError, "did not accept"):
            control.cycle_mode(notify=True)
        self.assertEqual(self.active_id, "mechrevo_office")
        self.ioctl.assert_not_called()
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())

    def test_hardware_failure_closes_device_and_does_not_announce_success(self):
        self.ioctl.side_effect = OSError("mode write failed")
        with self.assertRaisesRegex(OSError, "mode write failed"):
            control.cycle_mode(notify=True)
        self.close.assert_called_once_with(7)
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())


class ControlFailureTests(unittest.TestCase):
    def setUp(self):
        device = mock.Mock()
        device.exists.return_value = True
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(control, "EC_CONTROL_DEVICE", device).start()

    def test_dbus_transport_failure_is_not_replaced_by_default_mode(self):
        with mock.patch.object(control, "call_tccd_dbus", side_effect=OSError("bus down")), \
                self.assertRaises(OSError):
            control.get_current_mode_info()

    def test_malformed_dbus_profile_is_rejected(self):
        with mock.patch.object(control, "call_tccd_dbus", return_value="{}"), \
                self.assertRaisesRegex(RuntimeError, "no active profile"):
            control.get_current_mode_info()

    def test_mode_ioctl_failure_is_raised_and_fd_is_closed(self):
        with mock.patch.object(control.os, "open", return_value=7), \
                mock.patch.object(control.os, "close") as close, \
                mock.patch.object(control.fcntl, "ioctl", side_effect=OSError("ioctl failed")), \
                self.assertRaises(OSError):
            control.set_hardware_mode_led("gaming")
        close.assert_called_once_with(7)

    def test_mode_readback_mismatch_is_not_reported_as_success(self):
        def ioctl(_fd, command, argument, *_):
            if command == 0x8008EF14:
                argument[:4] = struct.pack("i", 0x10)
            return 0

        with mock.patch.object(control.os, "open", return_value=7), \
                mock.patch.object(control.os, "close") as close, \
                mock.patch.object(control.fcntl, "ioctl", side_effect=ioctl), \
                self.assertRaisesRegex(RuntimeError, "readback mismatch"):
            control.set_hardware_mode_led("gaming")
        close.assert_called_once_with(7)

    def test_root_only_mode_device_uses_fixed_sync_helper(self):
        with mock.patch.object(control.os, "open", side_effect=PermissionError(errno.EACCES, "root-only")), \
                mock.patch.object(control.os, "geteuid", return_value=1000), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch.object(control, "run_cmd", return_value="mechrevo_turbo") as command:
            self.assertEqual(control.sync_mode_led_from_profile("mechrevo_turbo"), "mechrevo_turbo")
        command.assert_called_once_with([
            "/usr/bin/pkexec", "--disable-internal-agent", "/usr/lib/mechrevo-control/mode-led-helper",
        ])

    def test_helper_readback_of_another_profile_is_not_cached_as_success(self):
        with mock.patch.object(control.os, "open", side_effect=PermissionError(errno.EACCES, "root-only")), \
                mock.patch.object(control.os, "geteuid", return_value=1000), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch.object(control, "run_cmd", return_value="mechrevo_office"), \
                self.assertRaisesRegex(RuntimeError, "档位已变化"):
            control.sync_mode_led_from_profile("mechrevo_turbo")

    def test_gaming_quiet_uses_the_gaming_hardware_mode_request(self):
        def ioctl(_fd, command, argument, *_):
            if command == 0x8008EF14:
                argument[:4] = struct.pack("i", 0)
            return 0

        with mock.patch.object(control.os, "open", return_value=7), \
                mock.patch.object(control.os, "close"), \
                mock.patch.object(control.fcntl, "ioctl", side_effect=ioctl):
            control.set_hardware_mode_led("gaming-quiet")

    def test_notification_failure_is_visible(self):
        with mock.patch.object(control.shutil, "which", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "notify-send"):
            control.send_notification("title", "message")

    def test_fan_boost_requires_enabled_fan_control_and_reports_only_the_profile(self):
        output = io.StringIO()
        with mock.patch.object(control, "call_tccd_dbus") as dbus, \
                mock.patch.object(control, "set_mode") as mode, redirect_stdout(output):
            for setting in (False, "true", None):
                dbus.return_value = json.dumps({"type": "s", "data": [
                    json.dumps({"fanControlEnabled": setting}),
                ]})
                with self.assertRaisesRegex(RuntimeError, "风扇控制未启用"):
                    control.set_fan("boost")
            mode.assert_not_called()
            dbus.return_value = json.dumps({"type": "s", "data": ['{"fanControlEnabled":true}']})
            control.set_fan("boost")
            mode.assert_called_once_with("boost")
        self.assertNotIn("100%", output.getvalue())

    def test_dashboard_preserves_sensors_when_optional_controls_fail(self):
        sensors = {"cpu_temp": "54.2 °C", "gpu_temp": "N/A", "fan1_rpm": "1320", "fan2_rpm": "N/A"}
        output = io.StringIO()
        with mock.patch.object(control, "read_hwmon_sensors", return_value=sensors), \
                mock.patch.object(control, "get_current_mode", side_effect=RuntimeError("tccd down")), \
                mock.patch.object(control, "get_battery_profile", side_effect=OSError("no battery control")), \
                mock.patch.object(control, "get_win_lock", return_value=False), \
                mock.patch.object(control, "touchpad_action", side_effect=RuntimeError("no touchpad")), \
                mock.patch.object(control, "get_fn_lock", return_value=True), \
                mock.patch.object(control, "get_screen_color_mode", return_value="standard"), \
                mock.patch("sys.argv", ["mechrevo-control", "status"]), redirect_stdout(output):
            self.assertEqual(control.main(), 0)
        for text in ("54.2 °C", "1320 RPM", "tccd down", "no battery control", "多媒体快捷键优先"):
            self.assertIn(text, output.getvalue())

    def test_fn_lock_permission_denial_uses_only_the_restricted_console_operation(self):
        endpoint = mock.Mock()
        endpoint.write_text.side_effect = PermissionError("root-only")
        endpoint.read_text.return_value = "1\n"
        with mock.patch.object(control, "FN_LOCK_PATH", endpoint), \
                mock.patch.object(control.os, "geteuid", return_value=1000), \
                mock.patch.object(control.shutil, "which", return_value=None), \
                mock.patch.object(control, "run_cmd") as command, redirect_stdout(io.StringIO()):
            control.set_fn_lock(True, notify=False)
            endpoint.read_text.return_value = "0\n"
            with self.assertRaisesRegex(RuntimeError, "回读不匹配"):
                control.set_fn_lock(True, notify=False)
        self.assertEqual(command.call_args_list, [
            mock.call(["/usr/bin/mechrevo-console", "oem", "set", "fn-lock", "on"]),
            mock.call(["/usr/bin/mechrevo-console", "oem", "set", "fn-lock", "on"]),
        ])

    def test_rgb_cli_uses_the_led_maximum_before_writing_color(self):
        with tempfile.TemporaryDirectory() as directory:
            led = Path(directory)
            for name, value in {"brightness": "1\n", "max_brightness": "4\n", "multi_intensity": "0 0 0\n"}.items():
                (led / name).write_text(value)
            with mock.patch.object(control, "RGB_LEDS_DIR", led), redirect_stdout(io.StringIO()), \
                    mock.patch("sys.argv", ["mechrevo-control", "rgb", "red", "4"]):
                self.assertEqual(control.main(), 0)
                self.assertEqual((led / "brightness").read_text(), "4\n")
                (led / "max_brightness").write_text("2\n")
                with mock.patch("sys.argv", ["mechrevo-control", "rgb", "green", "3"]), redirect_stderr(io.StringIO()):
                    self.assertEqual(control.main(), 1)
                self.assertEqual((led / "multi_intensity").read_text(), "255 0 0\n")

    def test_unavailable_color_temperature_does_not_save_or_notify(self):
        with mock.patch.object(control, "run_cmd") as command, \
                mock.patch.object(control, "get_state_file") as state, \
                mock.patch.object(control, "send_notification") as notify, \
                self.assertRaisesRegex(RuntimeError, "4500 K"):
            control.set_screen_color_mode("eyecare")
        command.assert_not_called()
        state.assert_not_called()
        notify.assert_not_called()

    def test_tccd_reload_signals_running_daemon_and_waits_for_profiles(self):
        expected = [{"id": profile["id"]} for profile in control.MECHREVO_PROFILES]
        with mock.patch.object(control, "run_cmd", side_effect=["active", ""]) as command, \
                mock.patch.object(control, "read_tccd_json", side_effect=[[], expected]) as profiles, \
                mock.patch.object(control.time, "sleep"):
            control.reload_tccd_profiles()
        self.assertEqual(profiles.call_count, 2)
        command.assert_called_with(["systemctl", "kill", "--signal=HUP", "--kill-whom=main", "tccd.service"])
        with mock.patch.object(control, "run_cmd", side_effect=["active", OSError("denied")]), \
                self.assertRaisesRegex(RuntimeError, "配置已保存，tccd 重载失败"):
            control.reload_tccd_profiles()



class ConfirmedProfileTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(control, "sync_oem_profiles"))
        self.bus = self.stack.enter_context(mock.patch.object(control, "call_tccd_dbus",
                                                              return_value='{"type":"b","data":[true]}'))
        self.active = self.stack.enter_context(mock.patch.object(control, "get_current_mode_info",
                                                                 return_value=("Gaming Quiet", "mechrevo_gaming_quiet")))
        self.led = self.stack.enter_context(mock.patch.object(control, "set_hardware_mode_led"))
        self.notify = self.stack.enter_context(mock.patch.object(control, "send_notification"))
        self.sleep = self.stack.enter_context(mock.patch.object(control.time, "sleep"))
        self.output = self.stack.enter_context(redirect_stdout(io.StringIO()))

    def test_quiet_mode_confirms_profile_before_lamp_or_success_notification(self):
        events = []
        profiles = iter([("Gaming", "mechrevo_gaming"), ("Quiet", "mechrevo_gaming_quiet")])
        def active():
            value = next(profiles)
            events.append(value[1])
            return value
        self.active.side_effect = active
        self.led.side_effect = lambda mode: events.append("led:" + mode)
        control.set_mode("gaming-quiet", notify=True)
        self.bus.assert_called_once_with("SetTempProfileById", "s", "mechrevo_gaming_quiet")
        self.assertEqual(events, ["mechrevo_gaming", "mechrevo_gaming_quiet", "led:gaming"])
        self.notify.assert_called_once()
        self.assertIn("[✓]", self.output.getvalue())

    def test_confirmed_cli_profile_uses_the_same_authorized_fallback(self):
        self.led.side_effect = PermissionError(errno.EACCES, "root-only")
        with mock.patch.object(control.os, "geteuid", return_value=1000), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch.object(control, "run_cmd", side_effect=RuntimeError("authorization denied")) as helper:
            with self.assertRaisesRegex(RuntimeError, "authorization denied"):
                control.set_mode("gaming-quiet", notify=True)
            self.notify.assert_not_called()
            self.assertNotIn("[✓]", self.output.getvalue())
            helper.side_effect = None
            helper.return_value = "mechrevo_gaming_quiet"
            control.set_mode("gaming-quiet", notify=True)
        self.notify.assert_called_once()
        self.assertIn("[✓]", self.output.getvalue())

    def test_mode_notifications_do_not_invent_watts_or_achieved_rpm(self):
        for mode, profile in (('office', 'mechrevo_office'),
                              ('gaming', 'mechrevo_gaming'),
                              ('gaming-quiet', 'mechrevo_gaming_quiet'),
                              ('turbo', 'mechrevo_turbo'),
                              ('boost', 'mechrevo_fan_boost')):
            with self.subTest(mode=mode):
                self.active.return_value = ('Saved custom parameters', profile)
                control.set_mode(mode, notify=True)
                message = self.notify.call_args.args[1]
                self.assertIn('保存', message)
                for unsupported in ('45W', '75W', '130W', '100% 满转速'):
                    self.assertNotIn(unsupported, message)

    def test_rejected_or_malformed_reply_never_writes_lamp_or_announces_success(self):
        for response in ('{"type":"b","data":[false]}', '{', '{}',
                         '{"type":"b","data":[1]}', '{"type":"s","data":[true]}'):
            with self.subTest(response=response):
                self.bus.return_value = response
                with self.assertRaises(RuntimeError):
                    control.set_mode("gaming-quiet", notify=True)
        self.active.assert_not_called()
        self.led.assert_not_called()
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())

    def test_profile_timeout_never_writes_lamp_or_announces_success(self):
        self.active.return_value = ("Gaming", "mechrevo_gaming")
        with mock.patch.object(control.time, "monotonic", side_effect=[10.0, 15.0]), \
                self.assertRaisesRegex(RuntimeError, "Timed out"):
            control.set_mode("gaming-quiet", notify=True)
        self.led.assert_not_called()
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())

    def test_profile_read_failure_is_propagated_before_lamp_or_success_notification(self):
        self.active.side_effect = OSError("bus disconnected")
        with self.assertRaisesRegex(OSError, "bus disconnected"):
            control.set_mode("gaming-quiet", notify=True)
        self.led.assert_not_called()
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())

    def test_switch_transport_failure_never_writes_lamp_or_announces_success(self):
        self.bus.side_effect = OSError("switch request disconnected")
        with self.assertRaisesRegex(OSError, "switch request disconnected"):
            control.set_mode("gaming-quiet", notify=True)
        self.active.assert_not_called()
        self.led.assert_not_called()
        self.notify.assert_not_called()
        self.assertNotIn("[✓]", self.output.getvalue())


class HotkeyStreamTests(unittest.TestCase):
    def run_pipe(self, payload, *, close_writer=False):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        if payload:
            os.write(writer, payload)
        if close_writer:
            os.close(writer)
        else:
            self.addCleanup(os.close, writer)
        real_select = select.select
        def ready(readers, writers, errors, timeout):
            result = real_select(readers, writers, errors, 0)
            if not result[0]:
                raise AssertionError("The F6 event was buffered; no second input should be needed")
            return result
        def stream(_path, mode, **kwargs):
            return os.fdopen(os.dup(reader), mode, **kwargs)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(Path, "exists", return_value=True))
        stack.enter_context(mock.patch.object(control, "open", side_effect=stream, create=True))
        stack.enter_context(mock.patch.object(control, "sync_oem_profiles"))
        stack.enter_context(mock.patch.object(control, "KeyboardSchedule"))
        stack.enter_context(mock.patch.object(control, "sync_mode_led_from_profile", return_value="mechrevo_gaming"))
        stack.enter_context(mock.patch.object(select, "select", side_effect=ready))
        stack.enter_context(redirect_stdout(io.StringIO()))
        return stack

    def test_one_complete_mode_chord_is_handled_without_a_later_input(self):
        class ModeHandled(Exception):
            pass
        chord = [(125, 1), (56, 1), (64, 1), (64, 0), (56, 0), (125, 0)]
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value) for code, value in chord)
        self.run_pipe(payload)
        with mock.patch.object(control, "cycle_mode", side_effect=ModeHandled) as cycle, \
                self.assertRaises(ModeHandled):
            control.run_daemon()
        cycle.assert_called_once_with(notify=True)

    def test_eof_is_a_visible_device_failure(self):
        self.run_pipe(b"", close_writer=True)
        with self.assertRaisesRegex(RuntimeError, "disconnected"):
            control.run_daemon()

    def test_short_input_event_is_a_visible_failure(self):
        self.run_pipe(b"short", close_writer=True)
        with self.assertRaisesRegex(RuntimeError, "Incomplete hotkey input event"):
            control.run_daemon()


class EcOnlyModeCycleTests(unittest.TestCase):
    def setUp(self):
        self.read = mock.patch.object(control, "read_hardware_mode").start()
        self.addCleanup(mock.patch.stopall)
        self.write = mock.patch.object(control, "write_hardware_mode").start()

    def test_cycle_order_matches_the_tcc_profile_order(self):
        for current, expected_name, expected_value in ((0xa0, "gaming", 0x00),
                                                       (0x00, "turbo", 0x10),
                                                       (0x10, "office", 0xa0)):
            with self.subTest(current=hex(current)):
                self.read.return_value = current
                self.write.reset_mock()
                self.assertEqual(control.cycle_hardware_mode(), expected_name)
                self.write.assert_called_once_with(expected_value)

    def test_unknown_mode_requests_gaming_without_guessing(self):
        self.read.return_value = 0x77
        self.assertEqual(control.cycle_hardware_mode(), "gaming")
        self.write.assert_called_once_with(0x00)

    def test_read_failure_does_not_write(self):
        self.read.side_effect = OSError("mode read failed")
        with self.assertRaisesRegex(OSError, "mode read failed"):
            control.cycle_hardware_mode()
        self.write.assert_not_called()

    def test_write_failure_is_propagated(self):
        self.read.return_value = 0x00
        self.write.side_effect = RuntimeError("mode write failed")
        with self.assertRaisesRegex(RuntimeError, "mode write failed"):
            control.cycle_hardware_mode()


class EcOnlyHotkeyStreamTests(unittest.TestCase):
    def run_pipe(self, payload, *, close_writer=False):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.write(writer, payload)
        if close_writer:
            os.close(writer)
        else:
            self.addCleanup(os.close, writer)
        real_select = select.select

        def ready(readers, writers, errors, timeout):
            result = real_select(readers, writers, errors, 0)
            if not result[0]:
                raise AssertionError("The EC-only F6 event was buffered")
            return result

        def stream(_path, mode, **kwargs):
            return os.fdopen(os.dup(reader), mode, **kwargs)

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(Path, "exists", return_value=True))
        stack.enter_context(mock.patch.object(control, "open", side_effect=stream, create=True))
        self.read = stack.enter_context(mock.patch.object(control, "read_hardware_mode", return_value=0x00))
        self.sync_profiles = stack.enter_context(mock.patch.object(control, "sync_oem_profiles"))
        self.sync_led = stack.enter_context(mock.patch.object(control, "sync_mode_led_from_profile"))
        self.get_profile = stack.enter_context(mock.patch.object(control, "get_current_mode_info"))
        self.touchpad = stack.enter_context(mock.patch.object(control, "toggle_touchpad"))
        self.read_uefi = stack.enter_context(mock.patch.object(control, "read_uefi_power_mode", return_value=0))
        self.write_uefi = stack.enter_context(mock.patch.object(control, "write_uefi_power_mode"))
        self.apply_tdp = stack.enter_context(mock.patch.object(control, "apply_mode_tdp", return_value=(95, 95, 215)))
        stack.enter_context(mock.patch.object(control, "KeyboardSchedule"))
        self.power_supported = stack.enter_context(mock.patch.object(control, "gm6bg0q_power_supported", return_value=True))
        stack.enter_context(mock.patch.object(select, "select", side_effect=ready))
        stack.enter_context(redirect_stdout(io.StringIO()))

    def test_ec_only_f6_uses_the_ec_path_and_never_calls_tccd(self):
        class ModeHandled(Exception):
            pass
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value)
                           for code, value in [(125, 1), (56, 1), (64, 1)])
        self.run_pipe(payload)
        with mock.patch.object(control, "cycle_hardware_mode", side_effect=ModeHandled) as cycle:
            with self.assertRaises(ModeHandled):
                control.run_daemon(ec_only=True)
        cycle.assert_called_once_with()
        self.assertEqual(self.read.call_count, 2)
        self.sync_profiles.assert_not_called()
        self.sync_led.assert_not_called()
        self.get_profile.assert_not_called()

    def test_ec_only_persists_uefi_power_mode_after_the_ec_cycle(self):
        class Synced(BaseException):
            pass
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value)
                           for code, value in [(64, 1)])
        self.run_pipe(payload)
        with mock.patch.object(control, "cycle_hardware_mode", return_value="turbo"):
            self.write_uefi.side_effect = Synced
            with self.assertRaises(Synced):
                control.run_daemon(ec_only=True)
        self.apply_tdp.assert_called_once_with("turbo")
        self.write_uefi.assert_called_once_with("turbo")
        self.read_uefi.assert_called_once_with()

    def test_ec_only_ignores_non_mode_keys(self):
        class ModeHandled(Exception):
            pass
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value)
                           for code, value in [(191, 1), (191, 0), (64, 1)])
        self.run_pipe(payload)
        with mock.patch.object(control, "cycle_hardware_mode", side_effect=ModeHandled) as cycle:
            with self.assertRaises(ModeHandled):
                control.run_daemon(ec_only=True)
        cycle.assert_called_once_with()
        self.touchpad.assert_not_called()

    def test_ec_only_startup_requires_the_mode_device(self):
        self.run_pipe(b"")
        self.read.side_effect = OSError("control device unavailable")
        with self.assertRaisesRegex(OSError, "control device unavailable"):
            control.run_daemon(ec_only=True)
        self.sync_profiles.assert_not_called()

    def test_ec_only_f6_rejects_unqualified_model_before_any_write(self):
        self.run_pipe(struct.pack("qqHHi", 0, 0, 1, 64, 1), close_writer=True)
        self.power_supported.return_value = False
        with mock.patch.object(control, "cycle_hardware_mode") as cycle, \
                self.assertRaisesRegex(RuntimeError, "disconnected"):
            control.run_daemon(ec_only=True)
        cycle.assert_not_called()
        self.apply_tdp.assert_not_called()
        self.write_uefi.assert_not_called()


class UefiPowerModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "UniWillVariable"
        raw = bytearray(184)
        raw[:4] = b"\x07\x00\x00\x00"
        raw[0x56] = 0
        self.path.write_bytes(raw)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(control, "uefi_power_mode_supported", return_value=True))
        self.stack.enter_context(mock.patch.object(control, "UEFI_POWER_MODE_EFIVAR", self.path))
        self.immutable = self.stack.enter_context(
            mock.patch.object(control, "_efivar_immutable", return_value=False))
        self.set_immutable = self.stack.enter_context(
            mock.patch.object(control, "_set_efivar_immutable"))

    def test_reads_the_documented_power_mode_offset(self):
        for value in (0, 1, 2, 3):
            raw = bytearray(self.path.read_bytes())
            raw[0x56] = value
            self.path.write_bytes(raw)
            self.assertEqual(control.read_uefi_power_mode(), value)

    def test_unrelated_payload_change_is_rejected(self):
        real_write = control.os.write

        def mutate_after_write(fd, data):
            written = real_write(fd, data)
            raw = bytearray(self.path.read_bytes())
            raw[0x10] ^= 0x01
            self.path.write_bytes(raw)
            return written

        with mock.patch.object(control.os, "write", side_effect=mutate_after_write), \
                self.assertRaisesRegex(RuntimeError, "unrelated byte"):
            control.write_uefi_power_mode("turbo")

    def test_writes_only_the_power_mode_byte(self):
        raw = bytearray(self.path.read_bytes())
        raw[0x10] = 0xaa
        raw[0x57] = 0xbb
        self.path.write_bytes(raw)
        self.assertEqual(control.write_uefi_power_mode("office"), 1)
        actual = self.path.read_bytes()
        self.assertEqual(actual[:4], b"\x07\x00\x00\x00")
        self.assertEqual(actual[0x56], 1)
        self.assertEqual(actual[0x10], 0xaa)
        self.assertEqual(actual[0x57], 0xbb)
        self.assertEqual(len(actual), len(raw))

    def test_round_trips_all_ordinary_modes(self):
        for key, value in (("office", 1), ("gaming", 0), ("turbo", 2)):
            with self.subTest(key=key):
                self.assertEqual(control.write_uefi_power_mode(key), value)
                self.assertEqual(control.read_uefi_power_mode(), value)

    def test_immutable_flag_is_restored(self):
        self.immutable.return_value = True
        control.write_uefi_power_mode("turbo")
        self.assertEqual(self.set_immutable.call_args_list,
                         [mock.call(self.path, False), mock.call(self.path, True)])

    def test_unsupported_identity_does_not_touch_nvram(self):
        with mock.patch.object(control, "uefi_power_mode_supported", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "not supported"):
                control.write_uefi_power_mode("turbo")
        self.assertEqual(self.path.read_bytes()[0x56], 0)

    def test_short_variable_is_rejected(self):
        self.path.write_bytes(b"\x07\x00\x00\x00short")
        with self.assertRaisesRegex(RuntimeError, "too short"):
            control.write_uefi_power_mode("turbo")

    def test_unknown_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown UEFI PowerMode"):
            control.write_uefi_power_mode("fan-boost")

    def test_efivarfs_fsync_einval_is_accepted(self):
        with mock.patch.object(control.os, "fsync",
                               side_effect=OSError(errno.EINVAL, "efivarfs fsync")):
            self.assertEqual(control.write_uefi_power_mode("turbo"), 2)
        self.assertEqual(self.path.read_bytes()[0x56], 2)

    def test_other_fsync_errors_are_visible(self):
        with mock.patch.object(control.os, "fsync",
                               side_effect=OSError(errno.EIO, "disk error")):
            with self.assertRaisesRegex(OSError, "disk error"):
                control.write_uefi_power_mode("turbo")


class ModeTdpProfileTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(control.Path, "exists", return_value=True))
        self.opened = self.stack.enter_context(mock.patch.object(control.os, "open", return_value=7))
        self.close = self.stack.enter_context(mock.patch.object(control.os, "close"))
        self.supported = self.stack.enter_context(mock.patch.object(control, "gm6bg0q_power_supported", return_value=True))
        self.values = [35, 35, 100]
        self.writes = []
        self.ioctl = self.stack.enter_context(mock.patch.object(control.fcntl, "ioctl", side_effect=self.mode_ioctl))

    def mode_ioctl(self, fd, command, argument, *_):
        self.assertEqual(fd, 7)
        if command in control.W_UW_TDP:
            index = control.W_UW_TDP.index(command)
            self.values[index] = struct.unpack("i", argument)[0]
            self.writes.append((index, self.values[index]))
        else:
            for bounds, values in ((control.R_UW_TDP_MIN, (35, 35, 100)),
                                   (control.R_UW_TDP_MAX, (95, 95, 215))):
                if command in bounds:
                    argument[:4] = struct.pack("i", values[bounds.index(command)])
                    return 0
            index = control.R_UW_TDP.index(command)
            argument[:4] = struct.pack("i", self.values[index])
        return 0

    def test_each_package_profile_writes_and_reads_pl1_pl2_pl4(self):
        for mode, values in (("office", (35, 35, 215)),
                             ("gaming", (80, 80, 215)),
                             ("turbo", (95, 95, 215))):
            with self.subTest(mode=mode):
                self.values = [35, 35, 100]
                self.writes = []
                self.assertEqual(control.apply_mode_tdp(mode), values)
                self.assertEqual(tuple(self.values), values)
                self.assertEqual(self.writes, [(0, values[0]), (1, values[1]), (2, values[2])])

    def test_readback_mismatch_is_visible(self):
        def mismatched(_fd, command, argument, *_):
            if command in control.W_UW_TDP:
                return 0
            return self.mode_ioctl(_fd, command, argument)
        with mock.patch.object(control.fcntl, "ioctl", side_effect=mismatched), \
                self.assertRaisesRegex(RuntimeError, "TDP readback mismatch"):
            control.apply_mode_tdp("office")

    def test_write_failure_rolls_back_previous_limits(self):
        self.values = [35, 35, 215]
        failed = False

        def fail_second_write(fd, command, argument, *_):
            nonlocal failed
            self.assertEqual(fd, 7)
            if command in control.W_UW_TDP:
                index = control.W_UW_TDP.index(command)
                if index == 1 and not failed:
                    failed = True
                    raise OSError("second PL write failed")
                self.values[index] = struct.unpack("i", argument)[0]
                return 0
            return self.mode_ioctl(fd, command, argument)

        with mock.patch.object(control.fcntl, "ioctl", side_effect=fail_second_write), \
                self.assertRaisesRegex(OSError, "second PL write failed"):
            control.apply_mode_tdp("turbo")
        self.assertEqual(self.values, [35, 35, 215])

    def test_no_override_values_are_rejected_before_any_write(self):
        self.values = [0, 0, 0]
        with self.assertRaisesRegex(RuntimeError, "cannot be restored"):
            control.apply_mode_tdp("turbo")
        self.assertEqual(self.values, [0, 0, 0])
        self.assertEqual(self.writes, [])

    def test_unqualified_model_is_rejected_before_open(self):
        self.supported.return_value = False
        with self.assertRaisesRegex(RuntimeError, "qualified GM6BG0Q"):
            control.apply_mode_tdp("turbo")
        self.opened.assert_not_called()

    def test_unknown_mode_is_rejected_before_open(self):
        with mock.patch.object(control.os, "open") as opened, \
                self.assertRaisesRegex(ValueError, "Unknown TDP mode"):
            control.apply_mode_tdp("fan-boost")
        opened.assert_not_called()


class TouchpadHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        helper = Path(self.tmp.name) / "touchpad-helper"
        helper.write_text("fixture")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(control, "TOUCHPAD_HELPER", helper))
        self.stack.enter_context(mock.patch.object(control.os, "geteuid", return_value=1000))
        self.run = self.stack.enter_context(mock.patch.object(control.subprocess, "run"))
        self.notify = self.stack.enter_context(mock.patch.object(control, "send_notification"))
        self.output = self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.helper = str(helper)
        self.reply(True)

    def reply(self, enabled, *, mixed=False, devices=None):
        if devices is None:
            devices = [{"name": "Touchpad", "enabled": enabled}]
        self.run.return_value = control.subprocess.CompletedProcess(
            [], 0, json.dumps({"ok": True, "enabled": enabled, "mixed": mixed, "devices": devices}), ""
        )

    def test_status_is_unprivileged_and_uses_actual_device_state(self):
        self.assertTrue(control.get_touchpad())
        self.assertEqual(self.run.call_args.args[0], [self.helper, "status"])

    def test_set_uses_only_the_installed_privileged_helper(self):
        self.reply(False)
        control.set_touchpad(False)
        self.assertEqual(self.run.call_args.args[0], ["/usr/bin/pkexec", self.helper, "off"])
        self.assertIn("已禁用", self.output.getvalue())

    def test_root_does_not_spawn_another_authorization_process(self):
        with mock.patch.object(control.os, "geteuid", return_value=0):
            control.set_touchpad(True)
        self.assertEqual(self.run.call_args.args[0], [self.helper, "on"])

    def test_hotkey_reports_success_only_after_verified_helper_result(self):
        self.reply(False)
        control.toggle_touchpad()
        self.assertEqual(self.run.call_args.args[0], ["/usr/bin/pkexec", self.helper, "toggle"])
        self.notify.assert_called_once()
        self.assertIn("已禁用", self.notify.call_args.args[1])

    def test_authorization_failure_does_not_emit_success(self):
        self.run.return_value = control.subprocess.CompletedProcess([], 127, "", "Not authorized")
        with self.assertRaisesRegex(RuntimeError, "Not authorized"):
            control.toggle_touchpad()
        self.notify.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")

    def test_command_timeout_does_not_emit_success(self):
        self.run.side_effect = control.subprocess.TimeoutExpired([], 40)
        with self.assertRaisesRegex(RuntimeError, "未完成"):
            control.toggle_touchpad()
        self.notify.assert_not_called()

    def test_helper_failure_preserves_diagnostic_and_rollback_errors(self):
        failure = {"ok": False, "error": "readback failed", "rollback_errors": ["pad disconnected"]}
        self.run.return_value = control.subprocess.CompletedProcess([], 1, json.dumps(failure), "")
        with self.assertRaisesRegex(RuntimeError, "readback failed.*pad disconnected"):
            control.toggle_touchpad()
        self.notify.assert_not_called()

    def test_invalid_and_missing_devices_are_not_reported_disabled(self):
        for payload in ("not json", "{}", '{"enabled": false, "mixed": false, "devices": []}'):
            with self.subTest(payload=payload):
                self.run.return_value = control.subprocess.CompletedProcess([], 0, payload, "")
                with self.assertRaises(RuntimeError):
                    control.get_touchpad()

    def test_write_readback_must_match_every_device(self):
        self.reply(True)
        with self.assertRaisesRegex(RuntimeError, "回读"):
            control.set_touchpad(False)
        self.assertEqual(self.output.getvalue(), "")

    def test_device_summary_inconsistency_is_rejected(self):
        self.reply(True, devices=[{"enabled": False}])
        with self.assertRaisesRegex(RuntimeError, "汇总"):
            control.get_touchpad()

    def test_mixed_state_is_visible_and_not_called_disabled(self):
        self.reply(False, mixed=True, devices=[{"enabled": False}, {"enabled": True}])
        result = control.touchpad_action("status")
        self.assertIn("部分启用", control.touchpad_summary(result))
        with self.assertRaisesRegex(RuntimeError, "不一致"):
            control.get_touchpad()
        with self.assertRaisesRegex(RuntimeError, "不一致"):
            control.toggle_touchpad()
        self.notify.assert_not_called()

    def test_restore_without_saved_state_is_a_noop(self):
        self.reply(None, devices=[])
        self.assertIsNone(control.restore_touchpad_state())

    def test_missing_helper_explains_installation_problem(self):
        Path(self.helper).unlink()
        with self.assertRaisesRegex(RuntimeError, "未安装"):
            control.get_touchpad()
        self.run.assert_not_called()

    def test_cli_toggle_uses_atomic_helper_action(self):
        self.reply(False)
        with mock.patch.object(control.sys, "argv", ["mechrevo-control", "touchpad", "toggle"]):
            self.assertEqual(control.main(), 0)
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.run.call_args.args[0][-1], "toggle")
        self.notify.assert_not_called()


class TouchpadHotkeyIndependenceTests(HotkeyStreamTests):
    def test_desktop_can_own_touchpad_hotkey_without_disabling_fn_lock(self):
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value)
                           for code, value in [(191, 1), (191, 0), (465, 1)])
        self.run_pipe(payload, close_writer=True)
        with mock.patch.object(control.sys, "argv", ["mechrevo-control", "daemon", "--no-touchpad-hotkey"]), \
                mock.patch.object(control, "toggle_fn_lock") as toggle_fn, \
                mock.patch.object(control, "toggle_touchpad") as toggle_pad, \
                redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(control.main(), 1)
        self.assertIn("Hotkey input device disconnected", stderr.getvalue())
        toggle_pad.assert_not_called()
        toggle_fn.assert_called_once_with(notify=True)

    def test_missing_brightness_helper_does_not_stop_touchpad_hotkey(self):
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, 1) for code in (228, 191))
        self.run_pipe(payload, close_writer=True)
        with mock.patch.object(control.shutil, "which", return_value=None), \
                mock.patch.object(control, "toggle_touchpad") as toggle, \
                self.assertRaisesRegex(RuntimeError, "disconnected"):
            control.run_daemon()
        toggle.assert_called_once_with()

    def test_mode_failure_without_tccd_keeps_subsequent_touchpad_key_working(self):
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value)
                           for code, value in [(64, 1), (64, 0), (191, 1), (191, 0)])
        self.run_pipe(payload, close_writer=True)
        with mock.patch.object(control, "sync_oem_profiles", side_effect=RuntimeError("tccd unavailable")), \
                mock.patch.object(control.time, "sleep"), \
                mock.patch.object(control, "cycle_mode", side_effect=RuntimeError("tccd unavailable")) as cycle, \
                mock.patch.object(control, "toggle_touchpad") as toggle, \
                self.assertRaisesRegex(RuntimeError, "disconnected"):
            control.run_daemon()
        cycle.assert_called_once_with(notify=True)
        toggle.assert_called_once_with()

    def test_touchpad_chord_works_when_tccd_is_unavailable(self):
        payload = b"".join(struct.pack("qqHHi", 0, 0, 1, code, value)
                           for code, value in [(191, 1), (191, 2), (191, 0)])
        self.run_pipe(payload, close_writer=True)
        with mock.patch.object(control, "sync_oem_profiles", side_effect=RuntimeError("tccd unavailable")), \
                mock.patch.object(control.time, "sleep"), \
                mock.patch.object(control, "toggle_touchpad") as toggle, \
                self.assertRaisesRegex(RuntimeError, "disconnected"):
            control.run_daemon()
        toggle.assert_called_once_with()

    def test_touchpad_error_keeps_the_daemon_listening(self):
        payload = struct.pack("qqHHi", 0, 0, 1, 191, 1)
        self.run_pipe(payload, close_writer=True)
        with mock.patch.object(control, "toggle_touchpad", side_effect=RuntimeError("denied")), \
                self.assertRaisesRegex(RuntimeError, "disconnected"):
            control.run_daemon()


class TouchpadSleepHookTests(unittest.TestCase):
    def test_hook_is_executable_and_only_runs_post(self):
        hook = ROOT / "scripts/mechrevo-touchpad-sleep"
        self.assertTrue(os.access(hook, os.X_OK))
        result = control.subprocess.run([str(hook), "pre"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/usr/lib/mechrevo-control/touchpad-helper restore-all", hook.read_text())


if __name__ == "__main__":
    unittest.main()
