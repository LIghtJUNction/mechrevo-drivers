"""Exercise the installed mode LED entry with a simulated device and tccd."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from test_mechrevo_hotkey import ROOT, load_control_module


class ModeLedHelperTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.helper = runpy.run_path(str(ROOT / "scripts/mechrevo_mode_led.py"))["main"]
        self.namespace = self.helper.__globals__
        control = load_control_module()
        self.controller = vars(control)
        self.controller["gm6px0x_profile_supported"] = mock.Mock(return_value=True)
        self.controller["EC_CONTROL_DEVICE"] = root / "tuxedo_io"
        self.controller["EC_CONTROL_DEVICE"].touch()
        self.namespace["LOCK"] = root / "mode-led.lock"
        self.namespace["DEVICE_ID"] = root / "device-id"
        self.namespace["DEVICE_ID"].write_text("241:0\n")
        self.device = SimpleNamespace(st_mode=stat.S_IFCHR, st_uid=0, st_rdev=os.makedev(241, 0))
        self.owner = ":1.16"
        self.uid = 0
        self.profile = "mechrevo_office"
        self.active_ids = []
        self.mode = 0
        self.writes = []
        self.methods = []
        self.ignore_write = False

    def call_bus(self, command, **options):
        self.assertEqual(command[:5], [
            "/usr/bin/busctl", "--system", "--timeout=2s", "--json=short", "call",
        ])
        self.assertEqual(options["env"], {"PATH": "/usr/bin", "LC_ALL": "C.UTF-8"})
        self.assertEqual(options["timeout"], 3)
        destination, method, args = command[5], command[8], command[9:]
        self.methods.append(method)
        if method == "GetNameOwner":
            self.assertEqual((destination, args), ("org.freedesktop.DBus", ["s", self.namespace["TCCD"]]))
            signature, value = "s", self.owner
        elif method == "GetConnectionUnixUser":
            self.assertEqual((destination, args), ("org.freedesktop.DBus", ["s", self.owner]))
            signature, value = "u", self.uid
        else:
            self.assertEqual((destination, method, args), (self.owner, "GetActiveProfileJSON", []))
            profile = self.active_ids.pop(0) if self.active_ids else self.profile
            signature, value = "s", json.dumps({"id": profile, "name": "Fixture"})
        return subprocess.CompletedProcess(command, 0, json.dumps({"type": signature, "data": [value]}), "")

    def ioctl(self, _device, request, argument, *_):
        if request == self.controller["R_UW_MODE"]:
            argument[:4] = struct.pack("i", self.mode)
        else:
            self.assertEqual(request, self.controller["W_UW_MODE"])
            value, = struct.unpack("i", argument)
            self.writes.append(value)
            if not self.ignore_write:
                self.mode = value

    def invoke(self, *args, uid=0):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(os, "geteuid", return_value=uid), \
                mock.patch.object(os, "fstat", return_value=self.device), \
                mock.patch.object(runpy, "run_path", return_value=self.controller) as load, \
                mock.patch.object(subprocess, "run", side_effect=self.call_bus), \
                mock.patch.object(self.namespace["fcntl"], "ioctl", side_effect=self.ioctl), \
                mock.patch("sys.argv", ["mode-led-helper", *args]), \
                redirect_stdout(output), redirect_stderr(errors):
            status = self.helper()
        if uid != 0 or args:
            load.assert_not_called()
        else:
            load.assert_called_once_with("/usr/bin/mechrevo-control")
        return status, output.getvalue().strip(), errors.getvalue()

    def test_sync_mirrors_trusted_active_profile_and_idles_when_already_set(self):
        self.assertEqual(self.invoke(), (0, "mechrevo_office", ""))
        self.assertEqual(self.invoke(), (0, "mechrevo_office", ""))
        self.assertEqual(self.writes, [0xa0])

    def test_no_profile_or_raw_byte_argument_can_enter_the_helper(self):
        for args, uid in ((("mechrevo_turbo",), 0), (("0x10",), 0), ((), 1000)):
            self.assertEqual(self.invoke(*args, uid=uid)[:2], (1, ""))
        self.assertEqual(self.methods, [])
        self.assertEqual(self.writes, [])

    def test_unqualified_machine_and_untrusted_tccd_fail_before_a_write(self):
        self.controller["gm6px0x_profile_supported"].return_value = False
        self.assertEqual(self.invoke()[:2], (1, ""))
        self.assertEqual(self.methods, [])
        self.controller["gm6px0x_profile_supported"].return_value = True
        self.uid = 1000
        self.assertEqual(self.invoke()[:2], (1, ""))
        self.assertEqual(self.methods, ["GetNameOwner", "GetConnectionUnixUser"])
        self.assertEqual(self.writes, [])

    def test_invalid_device_or_unknown_profile_cannot_write(self):
        self.namespace["DEVICE_ID"].write_text("242:0\n")
        self.assertIn("设备与内核注册信息不匹配", self.invoke()[2])
        self.profile = "user-custom-profile"
        self.assertIn("没有已知的 EC 模式", self.invoke()[2])
        self.assertEqual(self.writes, [])

    def test_profile_change_before_write_is_rejected_and_after_write_is_unconfirmed(self):
        self.active_ids = ["mechrevo_office", "mechrevo_turbo"]
        self.assertEqual(self.invoke()[:2], (1, ""))
        self.assertEqual(self.writes, [])
        self.active_ids = ["mechrevo_office", "mechrevo_office", "mechrevo_turbo"]
        self.assertEqual(self.invoke()[:2], (1, ""))
        self.assertEqual(self.writes, [0xa0])
        self.profile = "mechrevo_turbo"
        self.assertEqual(self.invoke(), (0, "mechrevo_turbo", ""))
        self.assertEqual(self.writes, [0xa0, 0x10])

    def test_io_readback_failure_does_not_emit_the_profile_id(self):
        self.ignore_write = True
        status, receipt, errors = self.invoke()
        self.assertEqual((status, receipt), (1, ""))
        self.assertIn("EC mode readback mismatch", errors)
        self.assertEqual(self.writes, [0xa0])
