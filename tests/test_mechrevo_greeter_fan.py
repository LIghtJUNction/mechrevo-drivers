"""Exercise the greeter guard with mock login, TCC and thermal state only."""
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

GUARD = Path(__file__).resolve().parents[1] / 'scripts/mechrevo-greeter-fan'


class DBusError(Exception):
    pass


class GreeterFan(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fn = runpy.run_path(str(GUARD))
        self.env = self.fn['monitor'].__globals__
        self.original = dict(fanControlEnabled=True, cpuSettingsEnabled=True,
                             stateMap=dict(power_ac='mechrevo_office'))
        for name, text in [('CONFIG', json.dumps(self.original)),
                           ('GPU', 'suspended'), ('AC', '1'), ('type', 'x86_pkg_temp'),
                           ('temp', '47000')]:
            (self.root / name).write_text(text)
        self.time = 0
        self.end = 'login'
        self.class_name = 'greeter'
        self.profile = 'mechrevo_office'
        self.collecting = False
        self.config, self.view = self.root / 'CONFIG', self.root / 'VIEW'
        self.pending = self.root / 'PENDING'
        self.commands = Mock()
        self.commands.run.return_value.stdout = 'running'
        # Model the daemon's private bind mount independently from the pathname.
        self.bound = None
        self.commands.run.side_effect = self.run_command
        zone = Mock()
        zone.glob.return_value = [self.root / 'type']
        self.env.update(CONFIG=self.config, VIEW=self.view, PENDING=self.pending, AC=self.root / 'AC',
                        GPU=self.root / 'GPU', qualified=lambda: True,
                        subprocess=self.commands, Path=lambda _: zone,
                        time=SimpleNamespace(monotonic=lambda: self.time, sleep=self.sleep))

    def run_command(self, args, **kwargs):
        if args == ['systemctl', 'restart', 'tccd.service']:
            self.bound = self.view.read_text() if self.view.exists() else None
        return self.commands.run.return_value

    def sleep(self, seconds):
        self.time += seconds
        self.assertLess(self.time, 45)
        if self.time >= 15:
            if self.end == 'load':
                (self.root / 'temp').write_text('75000')
            elif self.end == 'gpu':
                (self.root / 'GPU').write_text('active')
            elif self.end == 'battery':
                (self.root / 'AC').write_text('0')
            elif self.end == 'change':
                self.profile = 'mechrevo_gaming'

    def Get(self, interface, key, **kwargs):
        sid = 'c3' if self.time >= 15 and self.end == 'login' else 'c2'
        return {'ActiveSession': (sid, '/session'), 'Name': 'sddm',
                'Class': self.class_name}[key]

    def TccdVersion(self, **kwargs):
        return '3.0.10'

    def GetSettingsJSON(self, **kwargs):
        return self.bound if self.bound is not None else self.config.read_text()

    def GetActiveProfileJSON(self, **kwargs):
        return json.dumps({'id': self.profile})

    def GetSensorDataCollectionStatus(self, **kwargs):
        return self.collecting

    def monitor(self):
        self.call('monitor')

    def call(self, name):
        dbus = SimpleNamespace(SystemBus=Mock(), Interface=lambda *_: self, DBusException=DBusError)
        with patch.dict('sys.modules', dbus=dbus):
            self.fn[name]()

    def test_guard_and_cleanup(self):
        for event in ['login', 'load', 'gpu', 'battery', 'change']:
            with self.subTest(event=event):
                self.time, self.end = 0, event
                self.profile = 'mechrevo_office'
                (self.root / 'GPU').write_text('suspended')
                (self.root / 'AC').write_text('1')
                (self.root / 'temp').write_text('47000')
                self.commands.reset_mock()
                self.monitor()
                self.assertEqual(self.time, 15)
                self.assertEqual(json.loads(self.view.read_text()),
                                 dict(self.original, fanControlEnabled=False))
                self.assertEqual(self.commands.run.call_count, 1)
                self.assertTrue(self.pending.exists())
                self.call('software')
                self.assertFalse(self.view.exists())
                self.assertEqual(json.loads(self.config.read_text()), self.original)
                self.assertEqual(self.commands.run.call_args.args[0],
                                 ['systemctl', 'restart', 'tccd.service'])
                self.assertFalse(self.pending.exists())
                self.call('software')
                self.assertEqual(self.commands.run.call_count, 3)

    def test_no_takeover(self):
        for attr, value in [('profile', 'mechrevo_gaming'), ('collecting', True),
                            ('class_name', 'user')]:
            with patch.object(self, attr, value):
                self.monitor()
        self.config.write_text(json.dumps(dict(self.original, fanControlEnabled=False)))
        self.monitor()
        self.assertFalse(self.view.exists())
        self.commands.run.assert_not_called()

    def test_shutdown_never_restarts_tcc(self):
        for state in ('stopping', 'offline'):
            with self.subTest(state=state):
                self.view.touch()
                self.commands.reset_mock()
                self.commands.run.return_value.stdout = state
                self.call('software')
                self.assertFalse(self.view.exists())
                self.assertTrue(self.pending.exists())
                self.assertEqual(self.commands.run.call_count, 1)

    def test_entry_thermal_and_power_boundaries(self):
        for name, value, original in [('temp', '62000', '47000'), ('temp', '0', '47000'),
                                      ('AC', '0', '1'), ('GPU', 'active', 'suspended')]:
            with self.subTest(name=name, value=value):
                (self.root / name).write_text(value)
                self.monitor()
                self.assertFalse(self.view.exists())
                self.assertFalse(self.pending.exists())
                self.commands.run.assert_not_called()
                (self.root / name).write_text(original)

    def takeover(self):
        self.monitor()
        self.assertTrue(self.pending.exists())
        self.assertFalse(json.loads(self.bound)['fanControlEnabled'])
        self.commands.reset_mock()

    def assert_restored(self):
        self.assertFalse(self.view.exists())
        self.assertFalse(self.pending.exists())
        self.assertEqual(json.loads(self.GetSettingsJSON()), self.original)
        self.assertEqual(json.loads(self.config.read_text()), self.original)

    def test_recovery_retries_after_system_state_timeout(self):
        self.takeover()
        with patch.object(self.commands, 'run', Mock(side_effect=subprocess.TimeoutExpired('systemctl', 5))):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.call('software')
        self.assertFalse(self.view.exists())
        self.assertTrue(self.pending.exists())
        self.assertFalse(json.loads(self.GetSettingsJSON())['fanControlEnabled'])
        self.call('software')
        self.assert_restored()

    def test_recovery_retries_unknown_system_state(self):
        self.takeover()
        self.commands.run.return_value.stdout = 'unknown'
        with self.assertRaisesRegex(RuntimeError, 'system state'):
            self.call('software')
        self.assertFalse(self.view.exists())
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.commands.run.call_count, 1)
        self.commands.run.return_value.stdout = 'degraded'
        self.call('software')
        self.assert_restored()

    def test_view_unlink_failure_keeps_pending(self):
        self.takeover()
        unlink = Path.unlink
        def fail_unlink(path, *args, **kwargs):
            if path == self.view:
                raise OSError('simulated unlink failure')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_unlink):
            with self.assertRaises(OSError):
                self.fn['prepare_restore']()
        self.assertTrue(self.view.exists())
        self.assertTrue(self.pending.exists())
        self.call('software')
        self.assert_restored()

    def test_recovery_retries_failed_or_timed_out_restart(self):
        for error in (subprocess.CalledProcessError(1, 'systemctl'),
                      subprocess.TimeoutExpired('systemctl', 18)):
            with self.subTest(error=type(error).__name__):
                self.time = 0
                self.takeover()
                with patch.object(self.commands, 'run', Mock(side_effect=
                                  [self.commands.run.return_value, error])):
                    with self.assertRaises(type(error)):
                        self.call('software')
                self.assertFalse(self.view.exists())
                self.assertTrue(self.pending.exists())
                self.call('software')
                self.assert_restored()

    def test_restart_without_readback_is_not_success(self):
        self.takeover()
        stale = self.bound
        with patch.object(self, 'GetSettingsJSON', return_value=stale):
            with self.assertRaisesRegex(RuntimeError, 'recovery pending'):
                self.call('software')
        self.assertTrue(self.pending.exists())
        self.call('software')
        self.assert_restored()

    def test_dbus_startup_error_then_confirmation(self):
        self.takeover()
        with patch.object(self, 'GetSettingsJSON', side_effect=[DBusError(), json.dumps(self.original)]):
            self.call('software')
        self.assert_restored()
        self.assertEqual(self.commands.run.call_count, 2)

    def test_persistent_dbus_error_preserves_marker(self):
        self.takeover()
        with patch.object(self, 'GetSettingsJSON', side_effect=DBusError()):
            with self.assertRaisesRegex(RuntimeError, 'recovery pending'):
                self.call('software')
        self.assertTrue(self.pending.exists())
        self.call('software')
        self.assert_restored()

    def test_guard_cannot_reenter_while_recovery_pending(self):
        self.takeover()
        self.fn['prepare_restore']()
        self.assertTrue(self.pending.exists())
        self.assertFalse(self.view.exists())
        self.monitor()
        self.commands.run.assert_not_called()
        self.call('software')
        self.assert_restored()

    def test_marker_written_before_temporary_view_is_published(self):
        replace = Path.replace
        def fail_publish(path, target):
            if target == self.view:
                self.assertTrue(self.pending.exists())
                raise OSError('simulated interrupted publication')
            return replace(path, target)
        with patch.object(Path, 'replace', fail_publish):
            with self.assertRaises(OSError):
                self.monitor()
        self.assertFalse(self.view.exists())
        self.assertTrue(self.pending.exists())
        self.commands.run.assert_not_called()
        self.call('software')
        self.assert_restored()

    def test_takeover_restart_failure_can_be_restored(self):
        with patch.object(self.commands, 'run', Mock(side_effect=subprocess.CalledProcessError(1, 'systemctl'))):
            with self.assertRaises(subprocess.CalledProcessError):
                self.monitor()
        self.assertTrue(self.view.exists())
        self.assertTrue(self.pending.exists())
        self.fn['prepare_restore']()
        self.call('software')
        self.assert_restored()

    def test_recovery_preserves_user_settings_changed_during_guard(self):
        self.takeover()
        self.original['fanControlEnabled'] = False
        self.original['cpuSettingsEnabled'] = False
        self.config.write_text(json.dumps(self.original))
        self.call('software')
        self.assert_restored()

    def test_recovery_unit_lifecycle_contract(self):
        guard = GUARD.with_name('mechrevo-greeter-fan.service').read_text()
        recovery = GUARD.with_name('mechrevo-greeter-fan-recovery.service').read_text()
        self.assertIn('RuntimeDirectoryPreserve=yes', guard)
        self.assertIn('ExecCondition=/usr/bin/systemctl --quiet cat mechrevo-greeter-fan-recovery.service', guard)
        self.assertIn('OnSuccess=mechrevo-greeter-fan-recovery.service', guard)
        self.assertIn('OnFailure=mechrevo-greeter-fan-recovery.service', guard)
        self.assertIn('ExecStopPost=/usr/local/libexec/mechrevo-greeter-fan prepare-restore', guard)
        self.assertIn('After=mechrevo-greeter-fan.service', recovery)
        self.assertIn('Restart=on-failure', recovery)
        self.assertIn('RestartSec=5s', recovery)
        self.assertIn('StartLimitIntervalSec=0', recovery)

    def test_only_qualified_firmware(self):
        dmi = {'sys_vendor': 'MECHREVO', 'product_name': 'Kuangshi16Pro Series GM6PX0X',
               'board_name': 'GM6PX0X', 'bios_version': 'N.1.09MRO07'}
        self.env['DMI'] = self.root
        for field, value in dmi.items():
            (self.root / field).write_text(value)
        self.assertTrue(self.fn['qualified']())
        for field, value in dmi.items():
            (self.root / field).write_text(value + 'X')
            self.assertFalse(self.fn['qualified']())
            (self.root / field).write_text(value)
