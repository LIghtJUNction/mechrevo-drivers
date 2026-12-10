"""Exercise the greeter guard with mock login, TCC and thermal state only."""
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

GUARD = Path(__file__).resolve().parents[1] / 'scripts/mechrevo-greeter-fan'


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
        self.commands = Mock()
        self.commands.run.return_value.stdout = 'running'
        zone = Mock()
        zone.glob.return_value = [self.root / 'type']
        self.env.update(CONFIG=self.config, VIEW=self.view, AC=self.root / 'AC',
                        GPU=self.root / 'GPU', qualified=lambda: True,
                        subprocess=self.commands, Path=lambda _: zone,
                        time=SimpleNamespace(monotonic=lambda: self.time, sleep=self.sleep))

    def sleep(self, seconds):
        self.time += seconds
        self.assertLess(self.time, 45)
        if self.time >= 15:
            if self.end == 'load':
                (self.root / 'temp').write_text('80000')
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
        return (self.view if self.view.exists() else self.config).read_text()

    def GetActiveProfileJSON(self, **kwargs):
        return json.dumps({'id': self.profile})

    def GetSensorDataCollectionStatus(self, **kwargs):
        return self.collecting

    def monitor(self):
        dbus = SimpleNamespace(SystemBus=Mock(), Interface=lambda *_: self)
        with patch.dict('sys.modules', dbus=dbus):
            self.fn['monitor']()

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
                self.fn['software']()
                self.assertFalse(self.view.exists())
                self.assertEqual(json.loads(self.config.read_text()), self.original)
                self.assertEqual(self.commands.run.call_args.args[0],
                                 ['systemctl', '--no-block', 'restart', 'tccd.service'])
                self.fn['software']()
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
        self.view.touch()
        self.commands.run.return_value.stdout = 'stopping'
        self.fn['software']()
        self.assertFalse(self.view.exists())
        self.assertEqual(self.commands.run.call_count, 1)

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
